"""Confined prototype guest supervisor. Runs as outer guest UID 0.

Started by systemd.run from the read-only seed mounted at /mnt. It prepares
the job disk, the job cgroup, a broker-only Docker daemon and the job network
holder, launches each planned step through gp-enter under ptrace, waits for
it, cleans up and hashes its effects, and writes signed records to
/dev/ttyS1. Workflow code never runs in this process's namespaces or
credentials. Every wait has a deadline; the guest powers off at the end even
after an internal error.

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
EXEC_DEADLINE = 30
CANCEL_GRACE = 5
KILL_WAIT = 10
SAMPLE_SECONDS = 0.1
MAX_LOG_BYTES = 4 * 1024 * 1024
MANIFEST_ENTRIES = 10000
MANIFEST_BYTES = 1 << 30
CONTEXT_BYTES = 256 * 1024 * 1024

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
    stat = read("/proc/self/stat")
    fields = stat[stat.rindex(")") + 2:].split()
    return {"pid": os.getpid(), "start": int(fields[19])}


class Recorder:
    """Signs records and writes them to the supervisor-only serial port."""

    def __init__(self, key, run_id):
        self.key, self.run_id = key, run_id
        self.fd = os.open(CHANNEL, os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC)
        tty.setraw(self.fd)
        self.seq = 0
        self.lock = threading.Lock()
        self.ident = identity()

    def emit(self, kind, **fields):
        with self.lock:
            record = {"kind": kind, "seq": self.seq, "run_id": self.run_id,
                      "t": round(time.monotonic(), 3), "sup": self.ident, **fields}
            if kind == "end":
                record["records"] = self.seq + 1
            line = (records.encode(self.key, self.run_id, self.seq, record) + "\n").encode()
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


def manifest(top):
    """Map relative path -> facts for every entry under top, bounded."""
    result, hashed = {}, 0
    for parent, dirs, files in os.walk(top):
        dirs.sort()
        for name in sorted(dirs + files):
            entry = os.path.join(parent, name)
            rel = os.path.relpath(entry, top)
            info = os.lstat(entry)
            facts = {"uid": info.st_uid, "gid": info.st_gid, "mode": oct(info.st_mode & 0o7777)}
            if os.path.islink(entry):
                facts.update(type="link", target=os.readlink(entry)[:256])
            elif os.path.isdir(entry):
                facts["type"] = "dir"
            elif os.path.isfile(entry):
                facts.update(type="file", size=info.st_size)
                if hashed + info.st_size <= MANIFEST_BYTES:
                    facts["sha256"] = sha256_path(entry)
                    hashed += info.st_size
            else:
                facts["type"] = "other"
            result[rel] = facts
            if len(result) >= MANIFEST_ENTRIES:
                result["__truncated__"] = {"type": "truncated"}
                return result
    return result


def cgroup_counts(path):
    events = dict(line.split() for line in (read(path + "/pids.events", "") or "").splitlines() if " " in line)
    return {"pids.current": read(path + "/pids.current"), "pids.peak": read(path + "/pids.peak"),
            "pids.max": read(path + "/pids.max"), "pids.events.max": events.get("max")}


class Sampler(threading.Thread):
    """Samples job cgroup task counts and cgroups created during builds."""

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
            self.window = {"job": 0, "docker": 0, "steps": 0, "samples": 0}
            return window

    def begin_build(self):
        with self.lock:
            self.building, self.build_cgroups = True, set()

    def end_build(self):
        with self.lock:
            self.building = False
            return sorted(self.build_cgroups)

    def run(self):
        while not self.stop.is_set() and time.monotonic() < self.deadline:
            values = {}
            for key, path in (("job", GPJOB), ("docker", GPJOB + "/docker"), ("steps", GPJOB + "/steps")):
                try:
                    values[key] = int(read(path + "/pids.current", "0"))
                except ValueError:
                    values[key] = 0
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
                    self.window[key] = max(self.window[key], value)
                self.window["samples"] += 1
                self.build_cgroups |= found
            self.stop.wait(SAMPLE_SECONDS)


class Broker(threading.Thread):
    """Serves the narrow build/service API to the current step."""

    def __init__(self, sup):
        super().__init__(daemon=True)
        self.sup = sup
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.built = {}
        self.services = {}
        self.count = 0

    def run(self):
        path = BROKER_DIR + "/sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        os.chmod(path, 0o666)
        server.listen(4)
        server.settimeout(0.5)
        while not self.stop.is_set() and time.monotonic() < self.sup.deadline:
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            with conn:
                try:
                    self.handle(conn)
                except Exception as error:  # A broken request must not stop the broker.
                    self.sup.rec.emit("broker_error", error=f"{type(error).__name__}: {error}"[:300])
        server.close()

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
        """Copy a workspace subtree into a root-only staging dir without following links."""
        staging = f"{SUP}/ctx-{self.count}"
        os.mkdir(staging, 0o700)
        total = [0, 0]

        def copy_dir(src_fd, dst):
            for name in sorted(os.listdir(src_fd)):
                total[1] += 1
                if total[1] > 10000:
                    raise policy.Refusal("context-outside-workspace", "too many entries")
                info = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
                target = os.path.join(dst, name)
                if os.path.islink(target) or name in (".", ".."):
                    raise policy.Refusal("context-outside-workspace", "name")
                if (info.st_mode & 0o170000) == 0o040000:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src_fd)
                    try:
                        os.mkdir(target, 0o755)
                        copy_dir(fd, target)
                    finally:
                        os.close(fd)
                elif (info.st_mode & 0o170000) == 0o100000:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src_fd)
                    with os.fdopen(fd, "rb") as handle, open(target, "wb") as out:
                        while block := handle.read(1 << 20):
                            total[0] += len(block)
                            if total[0] > CONTEXT_BYTES:
                                raise policy.Refusal("context-outside-workspace", "too large")
                            out.write(block)
                    os.chmod(target, info.st_mode & 0o755)
                else:
                    raise policy.Refusal("context-outside-workspace", "symlink or special file")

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
        return staging

    def do_build(self, request):
        staging = None
        try:
            staging = self.copy_context(policy.context_parts(request["context"]))
            try:
                with open(staging + "/Dockerfile", encoding="utf-8") as handle:
                    text = handle.read(policy.MAX_DOCKERFILE_BYTES + 1)
            except (OSError, UnicodeDecodeError):
                raise policy.Refusal("dockerfile-instruction", "no readable Dockerfile")
            with self.lock:
                policy.check_dockerfile(text, set(self.built))
            self.sup.sampler.begin_build()
            rc, out, err = run(policy.build_argv(request["tag"], staging), timeout=300, env=docker_env())
            run_cgroups = self.sup.sampler.end_build()
            result = {"tag": request["tag"], "rc": rc, "result": "ok" if rc == 0 else "failed",
                      "run_cgroups": run_cgroups, "run_cgroups_under_job": bool(run_cgroups),
                      "telemetry_tail": (out + err)[-1500:]}
            if rc == 0:
                _, image, _ = docker("image", "inspect", "-f", "{{.Id}}", request["tag"])
                result["image_id"] = image.strip()
                with self.lock:
                    self.built[request["tag"]] = image.strip()
            return result
        finally:
            if staging:
                shutil.rmtree(staging, ignore_errors=True)

    def do_service_start(self, request):
        args = request.get("args", [])
        rc, out, err = run(policy.start_argv(request["name"], request["image"], args), timeout=60, env=docker_env())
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
        rc, _, err = run(policy.stop_argv(request["name"]), timeout=60, env=docker_env())
        with self.lock:
            if rc == 0:
                self.services.pop(request["name"], None)
        return {"name": request["name"], "rc": rc, "result": "ok" if rc == 0 else "failed",
                "telemetry_tail": err[-500:]}


class Supervisor:
    def __init__(self):
        self.plan = json.loads(open(SEED + "/plan.json").read())
        key = bytes.fromhex(open(SEED + "/run.key").read().strip())
        self.rec = Recorder(key, self.plan["run_id"])
        self.started = time.monotonic()
        self.deadline = self.started + self.plan["job_wall_seconds"]
        self.current_step = None
        self.netfd = None
        self.holder_net = None
        self.holder_id = None
        self.sampler = Sampler(self.deadline)
        self.broker = Broker(self)
        self.events_max = None

    # ---- setup -------------------------------------------------------
    def setup(self):
        rec = self.rec
        rec.emit("start", case=self.plan["case"], kernel=os.uname().release,
                 plan_sha256=sha256_path(SEED + "/plan.json"), gp_enter_sha256=sha256_path(GP_ENTER),
                 supervisor_sha256=sha256_path(os.path.abspath(__file__)),
                 policy_sha256=sha256_path(SEED + "/policy.py"), records_sha256=sha256_path(SEED + "/records.py"))
        for name, digest in self.plan["packages"].items():
            actual = sha256_path(f"{SEED}/packages/{name}")
            if actual != digest:
                raise RuntimeError(f"package digest mismatch {name}")
        os.makedirs(SUP, mode=0o700)
        os.makedirs(BROKER_DIR, mode=0o755)
        self.phase("dirs")
        rc, _, err = run(["mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard",
                          JOB_DEVICE], timeout=300)
        self.phase("mkfs", rc=rc)
        if rc != 0:
            raise RuntimeError("mkfs failed: " + err)
        os.makedirs(JOB, exist_ok=True)
        rc, _, err = run(["mount", "-o", "nosuid,nodev", JOB_DEVICE, JOB])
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
        self.sampler.start()
        self.broker.start()
        images = sorted(docker("images", "--format", "{{.Repository}}:{{.Tag}}")[1].split())
        rec.emit("setup", seconds=round(time.monotonic() - self.started, 3),
                 workspace_entries=len(os.listdir(JOB + "/workspace")), images=images,
                 outer_links=sorted(os.listdir("/sys/class/net")), job_cgroup=self.job_limits(),
                 holder_net=self.holder_net, docker=docker("version", "--format", "{{json .}}")[1][:2000],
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
        self.wroot_baseline = manifest(wroot)
        os.makedirs(JOB + "/workspace")
        os.chown(JOB + "/workspace", UID_BASE, UID_BASE)
        for name in ("stepout", "mnt", "fixture/bin", "fixture/svc-context"):
            os.makedirs(f"{JOB}/{name}", mode=0o755, exist_ok=True)
        os.makedirs(JOB + "/logs", mode=0o700)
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
            rc, _, err = run(["bsdtar", "-xf", f"{SEED}/packages/{name}", "-C", DOCKER_ROOT, "usr"], timeout=120)
            if rc != 0:
                raise RuntimeError(f"extract {name}: {err}")
        # runc re-executes itself for container init without LD_LIBRARY_PATH,
        # so libpathrs must be found through the outer ld.so cache. The
        # workload's /etc copy was taken before this point.
        write("/etc/ld.so.conf.d/gp-docker.conf", DOCKER_ROOT + "/usr/lib\n")
        rc, _, err = run(["ldconfig"], timeout=60)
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
                          "--", DOCKER_ROOT + "/usr/bin/dockerd", "--config-file", SUP + "/daemon.json"])
        if rc != 0:
            raise RuntimeError("dockerd start: " + err)
        for _ in range(150):
            if docker("version", timeout=5)[0] == 0:
                return
            time.sleep(0.2)
        raise RuntimeError("dockerd did not answer within 30 s")

    def start_holder(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            data = open(JOB + "/fixture/svc-context/svc", "rb").read()
            info = tarfile.TarInfo("svc")
            info.mode, info.size = 0o755, len(data)
            archive.addfile(info, io.BytesIO(data))
        rc, _, err = docker("import", "--change", 'ENTRYPOINT ["/svc"]', "-", "gp/jobnet:1",
                            data=buffer.getvalue(), timeout=120)
        if rc != 0:
            raise RuntimeError("holder import: " + err)
        rc, out, err = docker("run", "-d", "--name", policy.JOBNET, "--network", "none", "--user", "65534:65534",
                              "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                              "--restart", "no", "--cgroup-parent", "/gpjob/docker", "--memory", "64m",
                              "gp/jobnet:1", "hold", timeout=60)
        if rc != 0:
            raise RuntimeError("holder run: " + err)
        self.holder_id = out.strip()
        self.sampler.known.add(self.holder_id)
        pid = int(docker("inspect", "-f", "{{.State.Pid}}", policy.JOBNET)[1].strip())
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
        return sorted(line.split()[0] for line in (read("/proc/modules", "") or "").splitlines() if line)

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
            "argv": read(proc + "/cmdline", "").split("\0")[:8],
        }

    def service_checks(self, after):
        with self.broker.lock:
            services = dict(self.broker.services)
        for name, info in services.items():
            rc, out, _ = docker("inspect", "job-" + name)
            facts = {"name": name, "checked_after": after, "inspect_rc": rc}
            if rc == 0:
                state = json.loads(out)[0]
                host = state["HostConfig"]
                # Docker stores the resolved holder ID; name it only when it is ours.
                mode = host["NetworkMode"]
                named = "container:" + policy.JOBNET if mode == "container:" + self.holder_id else mode
                facts.update(running=state["State"]["Running"], user=state["Config"]["User"],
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
        """GET / on 127.0.0.1:8080 inside the job network namespace, from a short-lived child."""
        reader, writer = os.pipe()
        child = os.fork()
        if child == 0:
            try:
                os.close(reader)
                os.setns(self.netfd, os.CLONE_NEWNET)
                conn = socket.create_connection(("127.0.0.1", 8080), timeout=3)
                conn.sendall(b"GET / HTTP/1.0\r\nHost: localhost\r\n\r\n")
                data = b""
                while len(data) < 65536:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                os.write(writer, data[:65536])
            finally:
                os._exit(0)
        os.close(writer)
        data = b""
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            ready, _, _ = select.select([reader], [], [], 1)
            if ready:
                chunk = os.read(reader, 65536)
                if not chunk:
                    break
                data += chunk
        os.close(reader)
        os.waitpid(child, 0)
        head, _, body = data.partition(b"\r\n\r\n")
        return {"http_status": head.split(b"\r\n")[0].decode(errors="replace")[:80] if head else None,
                "body_sha256": sha256_bytes(body) if head else None, "body_bytes": len(body)}

    # ---- steps -------------------------------------------------------
    def step_argv(self, step):
        script = "/gp/steps/" + step["script"]
        shell = step.get("shell")
        if shell:
            return [shell, script]
        return ["/usr/bin/bash", "--noprofile", "--norc", "-eo", "pipefail", script]

    def run_steps(self):
        failed = False
        for step in self.plan["steps"]:
            if failed and not step.get("continue_on_error"):
                self.rec.emit("step_skipped", step=step["id"], reason="earlier step failed")
                continue
            outcome = self.run_step(step)
            if not outcome and not step.get("continue_on_error"):
                failed = True

    def run_step(self, step):
        sid = step["id"]
        cg = f"{GPJOB}/steps/{sid}"
        out = f"{JOB}/stepout/{sid}"
        os.mkdir(cg)
        os.mkdir(out, 0o755)
        os.chown(out, UID_BASE, UID_BASE)
        argv = self.step_argv(step)
        env = {"PATH": "/usr/local/bin:/usr/bin:/gp/bin", "HOME": "/root", "LANG": "C.UTF-8",
               "GITHUB_WORKSPACE": "/workspace", "GP_STEP_OUT": "/gp/out", "GP_FIXTURE": "/gp/fixture",
               "GP_STEP": sid, "CI": "true"}
        self.current_step = sid
        self.sampler.reset()
        events_before = cgroup_counts(GPJOB)["pids.events.max"]
        self.rec.emit("step_launch", step=sid, argv=argv, script_sha256=self.script_digests.get(step["script"]),
                      cgroup="/gpjob/steps/" + sid, attempt=1)
        enter = os.stat(GP_ENTER)
        try:
            shell_stat = os.stat(argv[0])
            expected = (shell_stat.st_dev, shell_stat.st_ino)
        except OSError:
            expected = None
        log_fd = os.open(f"{JOB}/logs/{sid}.log", os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
        null_fd = os.open("/dev/null", os.O_RDONLY | os.O_CLOEXEC)
        status_r, status_w = os.pipe()
        maxfd = os.sysconf("SC_OPEN_MAX")
        enter_argv = [GP_ENTER, cg, "4", JOB, sid, "--", *argv]
        pid = os.fork()
        if pid == 0:
            try:
                high = [fcntl.fcntl(fd, fcntl.F_DUPFD, 32) for fd in (status_w, self.netfd, null_fd, log_fd)]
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
        os.close(status_w)
        os.close(null_fd)
        os.close(log_fd)
        launched = time.monotonic()
        result = self.trace_launch(sid, pid, enter, expected, launched)
        if result == "exec":
            ok = self.wait_step(sid, step, pid, launched)
        else:
            ok = False
            diag = b""
            try:
                os.set_blocking(status_r, False)
                diag = os.read(status_r, 4096)
            except OSError:
                pass
            if result != "exec_unverified":
                self.rec.emit("step_launch_failed", step=sid, helper=result,
                              errno=parse_errno(diag), launcher_status=diag.decode(errors="replace")[:500])
        os.close(status_r)
        self.current_step = None
        self.cleanup_step(sid, cg)
        self.after_step(sid, step, out, events_before)
        return ok

    def trace_launch(self, sid, pid, enter, expected, launched):
        """Follow the child to the step exec. Return 'exec' or a failure label."""
        deadline = launched + EXEC_DEADLINE
        stage = "traceme"
        while True:
            got, status = waitpid_deadline(pid, WALL, deadline)
            if got == 0:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, WALL)
                return "exec_deadline"
            if os.WIFEXITED(status):
                return f"exited:{os.WEXITSTATUS(status)}"
            if os.WIFSIGNALED(status):
                return f"signaled:{os.WTERMSIG(status)}"
            sig, event = os.WSTOPSIG(status), status >> 16
            if stage == "traceme":
                if sig != signal.SIGSTOP:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, WALL)
                    return "traceme_stop_missing"
                ptrace(PTRACE_SETOPTIONS, pid, PTRACE_O_TRACEEXEC | PTRACE_O_EXITKILL)
                stage = "launcher"
                ptrace(PTRACE_CONT, pid, 0)
                continue
            if sig == signal.SIGTRAP and event == PTRACE_EVENT_EXEC and stage == "launcher":
                info = os.stat(f"/proc/{pid}/exe")
                if (info.st_dev, info.st_ino) != (enter.st_dev, enter.st_ino):
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, WALL)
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
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, WALL)
                    return "exec_unverified"
                ptrace(PTRACE_DETACH, pid, 0)
                return "exec"
            ptrace(PTRACE_CONT, pid, 0 if sig == signal.SIGTRAP else sig)

    def signal_cgroup(self, sid, sig):
        procs = (read(f"{GPJOB}/steps/{sid}/cgroup.procs", "") or "").split()
        for text in procs:
            try:
                os.kill(int(text), sig)
            except ProcessLookupError:
                pass
        return len(procs)

    def wait_step(self, sid, step, pid, launched):
        pidfd = os.pidfd_open(pid)
        poller = select.poll()
        poller.register(pidfd, select.POLLIN)
        timeout_at = min(launched + step.get("timeout_seconds", self.plan["step_timeout_seconds"]), self.deadline)
        cancel_at = launched + step["cancel_after_seconds"] if "cancel_after_seconds" in step else float("inf")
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
                kill_at = now + CANCEL_GRACE
            elif now >= kill_at:
                write(f"{GPJOB}/steps/{sid}/cgroup.kill", "1")
                actions.append({"signal": "SIGKILL", "via": "cgroup.kill", "at": round(now - launched, 3)})
                kill_at, hard_stop = float("inf"), now + KILL_WAIT
            elif now >= hard_stop:
                break
        os.close(pidfd)
        got, status = waitpid_deadline(pid, 0, time.monotonic() + KILL_WAIT)
        record = {"step": sid, "pid": pid, "initiated": initiated, "actions": actions,
                  "seconds": round(time.monotonic() - launched, 3)}
        if got == 0:
            record["outcome"] = "unreaped"
        elif os.WIFEXITED(status):
            record.update(outcome="exited", code=os.WEXITSTATUS(status))
        else:
            record.update(outcome="signaled", signal=os.WTERMSIG(status), core=os.WCOREDUMP(status))
        self.rec.emit("step_wait", **record)
        return record.get("outcome") == "exited" and record.get("code") == 0

    def cleanup_step(self, sid, cg):
        leftover = len((read(cg + "/cgroup.procs", "") or "").split())
        if leftover:
            write(cg + "/cgroup.kill", "1")
        deadline = time.monotonic() + KILL_WAIT
        while time.monotonic() < deadline and "populated 1" in (read(cg + "/cgroup.events", "") or ""):
            time.sleep(0.05)
        emptied = "populated 0" in (read(cg + "/cgroup.events", "") or "")
        removed = False
        if emptied:
            try:
                os.rmdir(cg)
                removed = True
            except OSError:
                pass
        self.rec.emit("step_cleanup", step=sid, leftover_killed=leftover, emptied=emptied, removed=removed)

    def after_step(self, sid, step, out, events_before):
        log = f"{JOB}/logs/{sid}.log"
        size = os.path.getsize(log)
        with open(log, "rb") as handle:
            head = handle.read(2000)
        if size > MAX_LOG_BYTES:
            os.truncate(log, MAX_LOG_BYTES)
        self.rec.emit("step_effects", step=sid, workspace=manifest(JOB + "/workspace"), out=manifest(out),
                      log_bytes=size, log_head_telemetry=head.decode(errors="replace"))
        window = self.sampler.reset()
        limits = self.job_limits()
        self.rec.emit("limits", step=sid, job=limits, sampled_max=window,
                      events_max_before=events_before)
        self.rec.emit("protection", step=sid, job_pids_max=read(GPJOB + "/pids.max"),
                      modules=self.modules(), outer_links=sorted(os.listdir("/sys/class/net")),
                      outer_usr_bin_gp_forged_absent=not os.path.lexists("/usr/bin/gp-forged"),
                      scripts_unchanged=all(sha256_path(f"{JOB}/steps/{n}") == d for n, d in self.script_digests.items()),
                      seed_scripts_unchanged=all(sha256_path(f"{SEED}/steps/{n}") == d for n, d in self.script_digests.items()))
        self.service_checks(sid)

    # ---- teardown ----------------------------------------------------
    def teardown(self):
        started = time.monotonic()
        changes = {}
        try:
            after = manifest(JOB + "/wroot")
            for rel, facts in after.items():
                if facts.get("type") == "file" and self.wroot_baseline.get(rel, {}).get("sha256") != facts.get("sha256"):
                    key = "usr/local/" + rel[len("usrlocal/"):] if rel.startswith("usrlocal/") else rel
                    changes[key] = {"sha256": facts.get("sha256"), "uid": facts["uid"]}
        except (AttributeError, OSError) as error:
            changes = {"error": str(error)}
        self.rec.emit("workload_root", changes=changes)
        self.broker.stop.set()
        self.sampler.stop.set()
        ids = docker("ps", "-aq")[1].split()
        if ids:
            docker("rm", "-f", *ids, timeout=60)
        left = docker("ps", "-aq")[1].split()
        populated = []
        for parent, dirs, _ in os.walk(GPJOB):
            for name in dirs:
                if "populated 1" in (read(os.path.join(parent, name, "cgroup.events"), "") or ""):
                    populated.append(os.path.relpath(os.path.join(parent, name), CG))
        self.rec.emit("teardown", containers_left=len(left), job_pids_current=read(GPJOB + "/pids.current"),
                      steps_cgroups_left=len(os.listdir(GPJOB + "/steps")) - len([n for n in os.listdir(GPJOB + "/steps")
                                                                                  if not os.path.isdir(f"{GPJOB}/steps/{n}")])
                      if os.path.isdir(GPJOB + "/steps") else None,
                      populated=populated, seconds=round(time.monotonic() - started, 3))
        run(["systemctl", "stop", "gp-docker"], timeout=30)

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
