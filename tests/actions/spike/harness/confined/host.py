"""Confined prototype host harness for the clean trial: one fresh offline KVM guest per call.

The only authorized use is the clean five-case trial recorded in
clean-20261214/spec.json. Each call runs one case, in the order K5, K1, K2,
K3, K4, and consumes one start in the fixed ledger (ledger.LEDGER_DIR) before
QEMU is invoked. A withheld, failed or interrupted start still counts, and a
start is refused when anything about the earlier ones is uncertain. There is
no option to change the ledger, the label or where records go.

Order of one start:

1. clean.verify_inputs(): the spec, the frozen manifest and the fixture file
   set, the K3 variant pin. Then the ISO and packages (opened read-only and
   hashed), svc and gp-enter built from source, the seed assembled from the
   plan's step scripts only.
2. ledger.reserve(): exclusive durable reservation, then a private run
   directory (0700) holding the run key (0600, created exclusively).
3. QEMU started paused (-S) in a t3build.slice scope; process limits,
   devices, storage and the parent disk's io.max verified; the HMP 'cont'
   permit sent only when every gate passes, and its prompt acknowledged.
4. A watchdog stops the scope when the guest overruns its wall budget or a
   serial file outgrows its byte budget.
5. Teardown: every step runs even when an earlier one failed. QEMU, its
   scope and the libvirt domain must be shown absent affirmatively before the
   VM directory is deleted; otherwise it is kept. Bounded serial copies.
6. validate.validate() on the copied records; the outcome is written once to
   the ledger.

  t3-build timeout 300s python3 -IB host.py --preflight --case K5
  t3-build timeout 3300s python3 -IB host.py --case K5

--preflight changes nothing: it re-checks inputs, the ledger's next start,
running guests and the host's I/O limit, and prints the result.
"""

import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clean  # noqa: E402
import ledger  # noqa: E402
import validate  # noqa: E402

FIXTURE = clean.FIXTURE
CACHE = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions")
VM_ROOT = Path("/mnt/SSD_NVME_4TB/Development/VMs")
BUILD_TMP = "/mnt/SSD_NVME_4TB/Development/Build/tmp"
EXPECTED_SOURCE = "/dev/nvme0n1p1"
QEMU = "/usr/bin/qemu-system-x86_64"
SLICE_DIR = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/t3build.slice")
ISO_UUID = "2026-12-01-16-10-24-00"
PREFIX = "gp-cf-"
JOB_DISK_BYTES = 8 * 1024 * 1024 * 1024
# Each serial file is bounded: the channel carries at most the 4 MiB the
# validator accepts, the console the same. Larger files are never read whole.
CHANNEL_LIMIT = 4 * 1024 * 1024
CONSOLE_LIMIT = 4 * 1024 * 1024
BOOT_MARGIN = 180
MONITOR_TIMEOUT = 10
DRAIN_JOIN = 5
QUIT_WAIT = 15
MONITOR_BUFFER = 65536
STDERR_KEEP = 4096
WATCH_INTERVAL = 0.5
SCOPE_GONE_WAIT = 15
SEED_FILES = ("supervisor.py", "records.py", "policy.py", "gp-broker")
GATE = validate.GATE


class HostError(RuntimeError):
    pass


def sha256_file(path):
    """Digest of a file opened read-only without following links."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise HostError(f"{Path(path).name} is not a regular file")
        digest = hashlib.sha256()
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args, timeout=60, check=True, env=None, cwd=None):
    """Run a helper with a bounded exit; output is captured, never inherited."""
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=timeout, env=env, cwd=cwd,
                          stdin=subprocess.DEVNULL)


def budgets():
    profile = clean.load_profile()["budgets"]
    spec = clean.load_spec()["budgets"]
    for key in ("setup_seconds", "cleanup_seconds", "job_wall_seconds", "logs_bytes"):
        if profile[key] != spec[key]:
            raise HostError(f"budget {key} differs between the profile and the clean spec")
    return profile


def guest_runtime(budget):
    return budget["setup_seconds"] + budget["job_wall_seconds"] + budget["cleanup_seconds"] + BOOT_MARGIN


# ---- affirmative absence -------------------------------------------------
def pgrep_pattern(name):
    return f"^{QEMU} -name {name}( |$)"


def process_absent(pid, name):
    """True only when the PID (if known) is gone and pgrep affirmatively finds nothing; raises when inconclusive."""
    if pid is not None and os.path.exists(f"/proc/{pid}"):
        return False
    result = run(["pgrep", "-f", "--", pgrep_pattern(name)], check=False, timeout=10)
    if result.returncode == 0:
        return False
    if result.returncode == 1 and not result.stdout.strip():
        return True
    raise HostError(f"pgrep inconclusive: exit {result.returncode}")


def no_guest_running():
    """True when no confined guest of any run exists; raises when pgrep is inconclusive."""
    result = run(["pgrep", "-f", "--", f"^{QEMU} -name {PREFIX}"], check=False, timeout=10)
    if result.returncode == 1 and not result.stdout.strip():
        return True
    if result.returncode == 0:
        return False
    raise HostError(f"pgrep inconclusive: exit {result.returncode}")


def scope_state(scope):
    result = run(["systemctl", "--user", "show", "--property=LoadState,ActiveState,SubState", "--", scope],
                 check=False, timeout=15)
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode != 0 or not {"LoadState", "ActiveState", "SubState"} <= set(props):
        raise HostError(f"scope query inconclusive: exit {result.returncode}")
    return props


def scope_absent(scope, wait=SCOPE_GONE_WAIT):
    """True when systemd reports the scope not-found, inactive and dead (it may need a moment to be collected)."""
    deadline = time.monotonic() + wait
    while True:
        props = scope_state(scope)
        if (props["LoadState"], props["ActiveState"], props["SubState"]) == ("not-found", "inactive", "dead"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def domain_absent(name):
    result = run(["virsh", "-c", "qemu:///session", "list", "--all", "--name"], check=False, timeout=30)
    if result.returncode != 0:
        raise HostError(f"domain listing failed: exit {result.returncode}")
    return name not in result.stdout.split()


class Steps:
    """Run named teardown steps independently, keeping each error instead of stopping."""

    def __init__(self):
        self.errors = {}

    def attempt(self, step, action, default=None):
        try:
            return action()
        except Exception as error:  # Each step is isolated; the error is kept for the record.
            self.errors[step] = f"{type(error).__name__}: {error}"[:300]
            return default


# ---- bounded I/O ---------------------------------------------------------
def copy_serial(path, dest, limit):
    """Copy at most limit bytes of a serial file. Returns facts; complete is False when it was larger."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise HostError(f"{Path(path).name} is not a regular file")
        data = handle.read(limit + 1)
    complete = len(data) <= limit and info.st_size == len(data)
    kept = data[:limit]
    out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(out, "wb") as handle:
        handle.write(kept)
        handle.flush()
        os.fsync(handle.fileno())
    ledger.sync_dir(Path(dest).parent)
    return {"bytes": len(kept) if complete else info.st_size, "complete": complete,
            "sha256": hashlib.sha256(kept).hexdigest() if complete else None}


class StreamTail(threading.Thread):
    """Drains a pipe to its end and keeps only the last STDERR_KEEP bytes."""

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream = stream
        self.tail = collections.deque(maxlen=STDERR_KEEP)
        self.received = 0

    def run(self):
        try:
            while chunk := os.read(self.stream.fileno(), 65536):
                self.received += len(chunk)
                self.tail.extend(chunk)
        except OSError:
            pass

    def text(self):
        return bytes(self.tail).decode(errors="replace")


class Monitor:
    """HMP over QEMU's stdin/stdout pipes; no socket exists. The buffer is bounded."""

    def __init__(self, proc):
        self.proc = proc
        self.buffer = b""
        self.lock = threading.Lock()

    def read_until(self, pattern, timeout):
        deadline = time.monotonic() + timeout
        fd = self.proc.stdout.fileno()
        while time.monotonic() < deadline:
            match = re.search(pattern, self.buffer)
            if match:
                text, self.buffer = self.buffer[:match.end()], self.buffer[match.end():]
                return text.decode(errors="replace")
            if len(self.buffer) > MONITOR_BUFFER:
                raise HostError("monitor output exceeded its buffer")
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                self.buffer += chunk
        return None

    def command(self, line, pattern=rb"\(qemu\) ", timeout=MONITOR_TIMEOUT):
        self.proc.stdin.write((line + "\n").encode())
        self.proc.stdin.flush()
        return self.read_until(pattern, timeout)

    def drain(self, stop):
        fd = self.proc.stdout.fileno()
        while not stop.is_set():
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                with self.lock:
                    self.buffer = (self.buffer + chunk)[-MONITOR_BUFFER:]


class Watchdog(threading.Thread):
    """Stops the guest's scope when it overruns its deadline or a serial file its byte budget."""

    def __init__(self, deadline, files, stop_scope):
        super().__init__(daemon=True)
        self.deadline, self.files, self.stop_scope = deadline, files, stop_scope
        self.stop = threading.Event()
        self.tripped = False
        self.reason = None

    def check(self):
        """Return a trip reason or None."""
        if time.monotonic() >= self.deadline:
            return "deadline"
        for path, limit in self.files:
            try:
                size = os.stat(path).st_size
            except OSError:
                return f"unreadable:{Path(path).name}"
            if size > limit:
                return f"serial_budget:{Path(path).name}"
        return None

    def run(self):
        while not self.stop.wait(WATCH_INTERVAL):
            reason = self.check()
            if reason:
                self.tripped, self.reason = True, reason
                try:
                    self.stop_scope()
                except Exception:  # Teardown repeats the stop and records any error.
                    pass
                return

    def facts(self):
        return {"tripped": self.tripped, "reason": self.reason}


# ---- seed ----------------------------------------------------------------
def build_seed(case_id, seed, scratch, run_id):
    """Populate the seed directory from pinned inputs. Returns facts for the host record."""
    pins = json.loads((FIXTURE / "pins.json").read_text())
    spec = clean.load_spec()
    facts = {"inputs": {}}
    iso = CACHE / pins["guest_iso"]["path"]
    if sha256_file(iso) != pins["guest_iso"]["sha256"]:
        raise HostError("ISO digest mismatch")
    facts["iso_sha256"] = pins["guest_iso"]["sha256"]
    (seed / "packages").mkdir(parents=True)
    packages = {}
    for rel, digest in sorted(pins["guest_packages"].items()):
        if sha256_file(CACHE / rel) != digest:
            raise HostError(f"package digest mismatch {Path(rel).name}")
        name = clean.seed_package_name(rel)
        shutil.copyfile(CACHE / rel, seed / "packages" / name, follow_symlinks=False)
        if sha256_file(seed / "packages" / name) != digest:
            raise HostError(f"package copy differs {name}")
        packages[name] = digest
    if packages != clean.seed_packages(pins):
        raise HostError("seed package set differs from the pins")
    facts["packages"] = packages

    gocache = scratch / "gocache"
    svc_out = scratch / "svc"
    env = {"PATH": "/usr/bin", "HOME": str(scratch), "GOCACHE": str(gocache), "GOPATH": str(scratch / "gopath"),
           "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOFLAGS": "-mod=mod", "CGO_ENABLED": "0",
           "TMPDIR": str(scratch)}
    run(["go", "build", "-trimpath", "-buildvcs=false", "-ldflags=-s -w -buildid=", "-o", str(svc_out), "."],
        timeout=300, env=env, cwd=FIXTURE / "svc")
    if sha256_file(svc_out) != pins["svc"]["sha256"]:
        raise HostError("svc build is not the pinned reproducible binary")
    facts["inputs"]["svc"] = pins["svc"]["sha256"]
    context = seed / "fixture" / "svc-context"
    context.mkdir(parents=True)
    shutil.copyfile(FIXTURE / "svc" / "Dockerfile", context / "Dockerfile")
    shutil.copyfile(svc_out, context / "svc")

    enter = seed / "gp-enter"
    run(["gcc", "-static", "-O2", "-Wall", "-Wextra", "-Werror", "-o", str(enter), str(HERE / "gp-enter.c")],
        timeout=120, env={"PATH": "/usr/bin", "TMPDIR": str(scratch)})
    facts["inputs"]["gp_enter"] = sha256_file(enter)
    for name in SEED_FILES:
        shutil.copyfile(HERE / name, seed / name)
        facts["inputs"][name] = sha256_file(seed / name)

    # Only the scripts of this case's plan, with the clean variant applied; the
    # historical K3 r1 is never copied.
    (seed / "steps").mkdir()
    for step in clean.case_plan(case_id, spec):
        target = seed / "steps" / step["script"]
        shutil.copyfile(step["_path"], target)
        if sha256_file(target) != step["sha256"]:
            raise HostError(f"step script copy differs {step['script']}")
    document = clean.plan_document(case_id, run_id, packages, spec=spec)
    (seed / "plan.json").write_bytes(clean.plan_bytes(document))
    facts["plan_sha256"] = sha256_file(seed / "plan.json")
    facts["steps"] = {p.name: sha256_file(p) for p in sorted((seed / "steps").iterdir())}
    return facts


def domain_xml(name, vm, iso):
    """Session-libvirt domain used only so t3-vm-check can classify the disks."""
    disks = [("cdrom", "sda", "sata", str(iso), True), ("disk", "vda", "virtio", str(vm / "seed.iso"), True),
             ("disk", "vdb", "virtio", str(vm / "job.img"), False)]
    disk_xml = "".join(
        f"<disk type='file' device='{device}'><driver name='qemu' type='raw'/>"
        f"<source file='{path}'/><target dev='{dev}' bus='{bus}'/>" + ("<readonly/>" if ro else "") + "</disk>"
        for device, dev, bus, path, ro in disks)
    return (f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>3584</memory><vcpu>2</vcpu>"
            f"<os><type arch='x86_64' machine='q35'>hvm</type></os><cpu mode='host-passthrough'/>"
            f"<devices>{disk_xml}</devices></domain>")


def storage_source(path):
    source = run(["findmnt", "-no", "SOURCE", "-T", str(path)], timeout=15).stdout.strip()
    return re.sub(r"\[.*\]$", "", source)


def parent_disk_majmin(partition):
    name = Path(partition).name
    parent = Path(os.path.realpath(f"/sys/class/block/{name}")).parent.name
    return (Path("/sys/class/block") / parent / "dev").read_text().strip()


def io_limit(io_max_text, device):
    """The io.max limits for device when at least one is finite, else None."""
    for line in io_max_text.splitlines():
        parts = line.split()
        if parts and parts[0] == device:
            limits = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
            if any(value != "max" for value in limits.values()):
                return limits
    return None


def check_parent_io():
    source = storage_source(VM_ROOT)
    majmin = parent_disk_majmin(source) if source.startswith("/dev/") else None
    limits = io_limit((SLICE_DIR / "io.max").read_text(), majmin) if majmin else None
    return {"source": source, "device": majmin, "limits": limits,
            "pass": source == EXPECTED_SOURCE and bool(limits) and any(
                k in limits and limits[k] != "max" for k in ("rbps", "wbps"))}


def check_cmdline(argv, vm, iso):
    problems = []
    joined = " ".join(argv)
    for required in ("-S", "-no-reboot"):
        if required not in argv:
            problems.append(f"missing {required}")
    for flag, value in (("-display", "none"), ("-nic", "none"), ("-machine", "q35,accel=kvm"), ("-smp", "2"),
                        ("-m", "3584"), ("-monitor", "stdio")):
        if not any(argv[i] == flag and argv[i + 1] == value for i in range(len(argv) - 1)):
            problems.append(f"missing {flag} {value}")
    for refused in ("-netdev", "virtio-net", "-virtfs", "-fsdev", "-qmp", "-vnc", "-spice", "socket", "-incoming",
                    "-chardev", "-device"):
        if refused in joined:
            problems.append(f"refused {refused}")
    drives = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-drive"]
    writable = [d for d in drives if "readonly=on" not in d]
    if len(drives) != 3 or writable != [f"if=virtio,format=raw,file={vm / 'job.img'}"]:
        problems.append("drives")
    if f"file={iso}" not in " ".join(drives) or f"file={vm / 'seed.iso'}" not in " ".join(drives):
        problems.append("ISO or seed drive missing")
    serials = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-serial"]
    if serials != [f"file:{vm / 'console.log'}", f"file:{vm / 'channel.log'}"]:
        problems.append("serials")
    return problems


def qemu_command(name, vm, kernel, initrd, iso):
    append = (f"cow_spacesize=1G archisobasedir=arch archisosearchuuid={ISO_UUID} "
              "console=ttyS0,115200 quiet loglevel=3 panic=3 "
              'systemd.run="/usr/bin/mount -o ro /dev/vda /mnt" '
              'systemd.run="/usr/bin/python3 -B -E -s /mnt/supervisor.py" '
              "systemd.run_success_action=poweroff systemd.run_failure_action=poweroff")
    return [
        QEMU, "-name", name, "-S", "-display", "none", "-monitor", "stdio", "-no-reboot", "-nic", "none",
        "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "3584",
        "-serial", f"file:{vm / 'console.log'}", "-serial", f"file:{vm / 'channel.log'}",
        "-pidfile", str(vm / "qemu.pid"),
        "-kernel", str(kernel), "-initrd", str(initrd), "-append", append,
        "-drive", f"media=cdrom,if=ide,format=raw,readonly=on,file={iso}",
        "-drive", f"if=virtio,format=raw,readonly=on,file={vm / 'seed.iso'}",
        "-drive", f"if=virtio,format=raw,file={vm / 'job.img'}",
    ]


def scope_command(scope, runtime):
    return ["systemd-run", "--user", "--quiet", "--collect", "--scope", f"--unit={scope}",
            "--slice=t3build.slice", "-p", "CPUQuota=200%", "-p", "TasksMax=512",
            "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0", "-p", f"RuntimeMaxSec={runtime}",
            "-p", "TimeoutStopSec=5s", "-p", "OOMPolicy=kill"]


def check_environment():
    tmp = os.environ.get("TMPDIR", "")
    if not (tmp == BUILD_TMP or tmp.startswith(BUILD_TMP + "/")):
        raise HostError("refusing to run outside t3-build (TMPDIR is not under Development/Build/tmp)")


# ---- preflight -----------------------------------------------------------
def preflight(case_id):
    """Read-only checks; never creates the ledger, a VM or a domain."""
    facts = {"case": case_id, "problems": []}
    problems = facts["problems"]

    def check(name, action):
        try:
            facts[name] = action()
        except Exception as error:  # Every check reports; the preflight itself never stops early.
            problems.append(f"{name}: {type(error).__name__}: {error}"[:300])

    check("environment", lambda: check_environment() or "t3-build")
    check("inputs", clean.verify_inputs)
    check("budgets", budgets)
    spec = clean.load_spec()

    def ledger_next():
        state = ledger.read_state(ledger.LEDGER_DIR, spec, clean.SPEC_SHA256)
        return {"exists": state["exists"], "reserved": len(state["reserved"]),
                "next_index": ledger.next_start(state, spec, case_id)}
    check("ledger", ledger_next)

    def cache_pins():
        pins = json.loads((FIXTURE / "pins.json").read_text())
        if sha256_file(CACHE / pins["guest_iso"]["path"]) != pins["guest_iso"]["sha256"]:
            raise HostError("ISO digest mismatch")
        for rel, digest in pins["guest_packages"].items():
            if sha256_file(CACHE / rel) != digest:
                raise HostError(f"package digest mismatch {Path(rel).name}")
        return "verified"
    check("cache", cache_pins)

    def no_guest():
        if not no_guest_running():
            raise HostError("a confined guest is running")
        return "none"
    check("guests", no_guest)
    check("parent_io", check_parent_io)
    check("tools", lambda: {t: bool(shutil.which(t)) for t in ("t3-vm-check", "virsh", "systemd-run", "xorriso",
                                                               "bsdtar", "go", "gcc", "pgrep")} | {
        "qemu": os.access(QEMU, os.X_OK), "slice": SLICE_DIR.is_dir(), "vm_root": VM_ROOT.is_dir()})
    tools = facts.get("tools") or {}
    if not tools or not all(tools.values()):
        problems.append("tools: " + ",".join(k for k, v in tools.items() if not v))
    if (facts.get("parent_io") or {}).get("pass") is not True:
        problems.append("parent_io: no finite limit on the VM disk")
    facts["ok"] = not problems
    return facts


# ---- one start -----------------------------------------------------------
def gate_checks(record, vm, iso, scope, monitor, pid, expect):
    checks = record["checks"]
    exe = os.readlink(f"/proc/{pid}/exe")
    argv = [a.decode() for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]
    checks["qemu_binary"] = {"exe_is_qemu": exe == QEMU, "pass": exe == QEMU}
    problems = check_cmdline(argv, vm, iso)
    checks["qemu_devices"] = {"problems": problems, "pass": not problems}
    line = next(l for l in Path(f"/proc/{pid}/cgroup").read_text().splitlines() if l.startswith("0::"))
    group = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    values = {k: (group / k).read_text().strip() for k in ("cpu.max", "memory.max", "memory.swap.max", "pids.max")}
    in_slice = group.parent == SLICE_DIR and group.name == scope
    checks["host_cgroup"] = {"values": values, "in_t3build_slice": in_slice, "pass": in_slice and values == expect}
    checks["host_parent_io"] = check_parent_io()
    writable = [vm / "job.img", vm / "console.log", vm / "channel.log", vm / "qemu.pid"]
    source = storage_source(vm)
    locations = {p.name: {"regular": p.is_file() and not p.is_symlink(), "parent_is_vm": p.parent == vm,
                          "source": storage_source(p)} for p in writable}
    checks["vm_state_location"] = {"files": {k: {kk: vv for kk, vv in v.items() if kk != "source"}
                                             for k, v in locations.items()},
                                   "pass": source == EXPECTED_SOURCE and all(
                                       f["regular"] and f["parent_is_vm"] and f["source"] == EXPECTED_SOURCE
                                       for f in locations.values())}
    status = monitor.command("info status")
    paused = status is not None and "VM status: paused (prelaunch)" in status
    checks["qemu_paused"] = {"answer": (status or "").replace("(qemu)", "").strip()[-120:], "pass": paused}
    checks["serial_before_permit"] = {"console": (vm / "console.log").stat().st_size,
                                      "channel": (vm / "channel.log").stat().st_size}


def release_monitor(monitor, drain_thread, stop_drain, errors):
    """Stop the monitor drain thread before teardown reads the monitor itself.

    Two readers on QEMU's stdout could each take part of the reply. When the
    drain thread does not stop in time, the monitor is not used again:
    teardown falls back to stopping the scope, and the error blocks success.
    Returns the monitor teardown may use, or None.
    """
    stop_drain.set()
    if drain_thread is None:
        return monitor
    drain_thread.join(timeout=DRAIN_JOIN)
    if drain_thread.is_alive():
        errors.append(f"monitor drain did not stop within {DRAIN_JOIN} s")
        return None
    return monitor


def stop_launcher(proc, scope, monitor, steps):
    if proc is None or proc.poll() is not None:
        return
    if monitor is not None:
        steps.attempt("quit", lambda: monitor.command("quit", pattern=rb"$^", timeout=1))
        try:
            proc.wait(timeout=10)
            return
        except subprocess.TimeoutExpired:
            pass
    steps.attempt("stop_scope", lambda: run(["systemctl", "--user", "stop", "--", scope], timeout=30))
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    steps.attempt("kill_launcher", proc.kill)
    steps.attempt("wait_launcher", lambda: proc.wait(timeout=10))


def quit_paused(proc, monitor):
    """Quit a guest that never received the permit through its monitor; facts for the host record.

    The guest must still report paused (prelaunch) right before the quit,
    and the launcher must then exit by itself within QUIT_WAIT. Raises
    HostError otherwise, so teardown force-stops it and the start fails
    instead of counting as withheld.
    """
    facts = {"method": "monitor_quit", "paused_before_quit": False, "quit_sent": False, "launcher_exit": None}
    status = monitor.command("info status")
    facts["paused_before_quit"] = status is not None and "VM status: paused (prelaunch)" in status
    if not facts["paused_before_quit"]:
        raise HostError("guest not paused before quit")
    proc.stdin.write(b"quit\n")
    proc.stdin.flush()
    facts["quit_sent"] = True
    try:
        facts["launcher_exit"] = proc.wait(timeout=QUIT_WAIT)
    except subprocess.TimeoutExpired:
        raise HostError(f"launcher did not exit within {QUIT_WAIT} s of quit") from None
    if facts["launcher_exit"] != 0:
        raise HostError(f"launcher exited {facts['launcher_exit']} after quit")
    return facts


def vm_check_facts(result):
    """Classify t3-vm-check output: every disk must be on the development device."""
    rows = [line.split()[0] for line in result.stdout.splitlines()[1:] if line.strip()]
    return {"exit": result.returncode, "classes": rows, "pass": result.returncode == 0 and rows == ["dev"] * 3}


def admit_qemu(record):
    """Refuse to invoke QEMU unless the storage check passed."""
    if (record["checks"].get("vm_check") or {}).get("pass") is not True:
        raise HostError("t3-vm-check did not pass; QEMU was not invoked")


def make_scratch():
    return Path(tempfile.mkdtemp(prefix="gp-cf.", dir=os.environ["TMPDIR"]))


def remove_owned(path):
    """Remove a scratch tree this process created; True when it is gone.

    Refuses anything that is not a real directory owned by this user, and
    removes without following links (shutil.rmtree's fd-based walk).
    """
    if not os.path.lexists(path):
        return True
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise HostError(f"refusing to remove {Path(path).name}: not an owned directory")
    shutil.rmtree(path)
    return not os.path.lexists(path)


def write_run_key(run_dir, key):
    fd = os.open(run_dir / "run.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(key.hex() + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    ledger.sync_dir(run_dir)


def failed_outcome(errors):
    """A definitive outcome for a reserved start that failed outside the normal finish path."""
    return {"teardown_verified": False, "host_errors": list(errors) or ["unrecorded host failure"],
            "validator_passes": False, "job_result": None, "permit": None}


def start(case_id):
    """Run one reserved start in the fixed ledger. Returns the summary printed for the parent."""
    return _start(case_id, ledger.LEDGER_DIR)


def _start(case_id, root):
    """start() with the ledger root passed in, so offline tests never touch the real ledger."""
    check_environment()
    inputs = clean.verify_inputs()
    spec = clean.load_spec()
    budget = budgets()
    profile = clean.load_profile()
    cases = clean.load_cases()
    case = cases["cases"][case_id]
    if not no_guest_running():
        raise HostError("another confined guest is running; one VM at a time")

    label = f"clean-{case_id}"
    name = f"{PREFIX}{label.lower()}-{secrets.token_hex(4)}"
    scope = f"{name}.scope"
    vm = VM_ROOT / name
    run_id = secrets.token_hex(16)
    key = secrets.token_bytes(32)
    scratch = make_scratch()
    try:
        seed = scratch / "seed"
        seed.mkdir(mode=0o700)
        seed_facts = build_seed(case_id, seed, scratch, run_id)
        # Nothing up to here consumed a start; a refused reservation leaves no scratch behind.
        reservation = ledger.reserve(root, spec, clean.SPEC_SHA256, case_id)
    except BaseException:
        remove_owned(scratch)
        raise
    # From here on every path leaves an outcome when the ledger can still be written.
    try:
        return run_reserved(reservation, case_id, case, spec, budget, profile, inputs, seed_facts, label, name,
                            scope, vm, run_id, key, scratch, seed)
    except BaseException as error:
        errors = [f"{type(error).__name__}: {error}"[:300]]
        try:
            if not remove_owned(scratch):
                errors.append("scratch not removed")
        except Exception as failure:
            errors.append(f"scratch: {type(failure).__name__}: {failure}"[:300])
        summary = {"case": case_id, "start_index": reservation.index, **failed_outcome(errors),
                   "outcome_written": False}
        if not reservation.outcome_written:
            try:
                reservation.record_outcome(spec, failed_outcome(errors))
                summary["outcome_written"] = True
            except Exception as failure:
                summary["host_errors"].append(f"outcome: {type(failure).__name__}: {failure}"[:300])
        if not isinstance(error, Exception):
            raise
        return summary
    finally:
        reservation.close()


def run_reserved(reservation, case_id, case, spec, budget, profile, inputs, seed_facts, label, name, scope, vm,
                 run_id, key, scratch, seed):
    run_dir = reservation.make_run_dir()
    write_run_key(run_dir, key)
    expect = {k: v for k, v in profile["host_checks"][0]["expect"].items() if k != "slice"}
    expect.update(case.get("host_expect_override", {}))
    pins = json.loads((FIXTURE / "pins.json").read_text())
    iso = CACHE / pins["guest_iso"]["path"]
    record = {"format": clean.HOST_RECORD_FORMAT, "authorization": spec["authorization"], "case": case_id,
              "label": label, "run_id": run_id, "start_index": reservation.index,
              "vm_name_digest": hashlib.sha256(name.encode()).hexdigest()[:16],
              "inputs": dict(inputs, iso=seed_facts["iso_sha256"], packages=seed_facts["packages"]),
              "seed": {"plan_sha256": seed_facts["plan_sha256"], "steps": seed_facts["steps"],
                       "inputs": seed_facts["inputs"]},
              "host_expect": expect, "checks": {},
              "permit": {"verified": False, "cont_sent": False, "cont_ack": None},
              "watchdog": {"tripped": False, "reason": None}, "host_errors": []}
    errors = record["host_errors"]
    proc, monitor, defined, vm_created, pid = None, None, False, False, None
    stop_drain = threading.Event()
    drain_thread = None
    stderr_tail = None
    watchdog = None
    started = time.monotonic()
    runtime = guest_runtime(budget)
    try:
        (seed / "run.key").write_text(key.hex() + "\n")
        os.chmod(seed / "run.key", 0o600)
        vm.mkdir(mode=0o700)
        vm_created = True
        kernel, initrd = vm / "vmlinuz-linux", vm / "initramfs-linux.img"
        for member, target in (("arch/boot/x86_64/vmlinuz-linux", kernel),
                               ("arch/boot/x86_64/initramfs-linux.img", initrd)):
            with open(target, "xb") as handle:
                subprocess.run(["bsdtar", "-xOf", str(iso), member], stdout=handle, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, check=True, timeout=120)
        run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", str(vm / "seed.iso"), str(seed)], timeout=300)
        record["seed"]["iso_sha256"] = sha256_file(vm / "seed.iso")
        with open(vm / "job.img", "xb") as handle:
            handle.truncate(JOB_DISK_BYTES)
        for serial in ("console.log", "channel.log"):
            (vm / serial).touch(mode=0o600, exist_ok=False)
        (vm / "domain.xml").write_text(domain_xml(name, vm, iso))
        run(["virsh", "-c", "qemu:///session", "define", "--validate", str(vm / "domain.xml")], timeout=30)
        defined = True
        check = run(["t3-vm-check", "--connect", "qemu:///session", name], check=False, timeout=60)
        record["checks"]["vm_check"] = vm_check_facts(check)
        admit_qemu(record)

        proc = subprocess.Popen(scope_command(scope, runtime + 30) + qemu_command(name, vm, kernel, initrd, iso),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        launched = time.monotonic()
        stderr_tail = StreamTail(proc.stderr)
        stderr_tail.start()
        monitor = Monitor(proc)
        banner = monitor.read_until(rb"\(qemu\) ", 20)
        text = (vm / "qemu.pid").read_text().strip() if (vm / "qemu.pid").exists() else ""
        pid = int(text) if text.isdigit() else None
        if banner is None or pid is None:
            raise HostError("QEMU monitor or pidfile missing")
        record["qemu"] = {"monitor_seconds": round(time.monotonic() - launched, 3)}
        gate_checks(record, vm, iso, scope, monitor, pid, expect)
        checks = record["checks"]
        failed = [c for c in GATE if checks.get(c, {}).get("pass") is not True]
        if failed or checks["serial_before_permit"] != {"console": 0, "channel": 0}:
            # A withheld permit is the expected K5 result, not a host error,
            # but only after a clean monitor quit of the still-paused guest.
            record["permit"]["refused"] = failed
            # Placeholder first, so a quit that raises leaves no successful-looking facts.
            record["shutdown"] = {"method": "monitor_quit", "paused_before_quit": None, "quit_sent": None,
                                  "launcher_exit": None}
            record["shutdown"] = quit_paused(proc, monitor)
            record["qemu_exit"] = proc.returncode
            record["timed_out"] = False
        else:
            record["permit"]["verified"] = True
            record["permit"]["seconds_after_launch"] = round(time.monotonic() - launched, 3)
            record["permit"]["cont_sent"] = True
            ack = monitor.command("cont")
            record["permit"]["cont_ack"] = ack is not None
            if ack is None:
                raise HostError("QEMU did not acknowledge cont")
            watchdog = Watchdog(launched + runtime, ((vm / "channel.log", CHANNEL_LIMIT),
                                                     (vm / "console.log", CONSOLE_LIMIT)),
                                lambda: run(["systemctl", "--user", "kill", "--signal=SIGKILL", "--", scope],
                                            timeout=30))
            watchdog.start()
            drain_thread = threading.Thread(target=monitor.drain, args=(stop_drain,), daemon=True)
            drain_thread.start()
            try:
                proc.wait(timeout=runtime + 60)
                record["timed_out"] = False
            except subprocess.TimeoutExpired:
                record["timed_out"] = True
                errors.append("guest exceeded its runtime")
            watchdog.stop.set()
            watchdog.join(timeout=5)
            record["watchdog"] = watchdog.facts()
            if watchdog.tripped:
                record["timed_out"] = record["timed_out"] or watchdog.reason == "deadline"
                errors.append(f"watchdog: {watchdog.reason}")
            record["qemu_exit"] = proc.returncode
            record["guest_wall_seconds"] = round(time.monotonic() - launched, 3)
    except Exception as error:  # Teardown below runs for every failure.
        errors.append(f"{type(error).__name__}: {error}"[:500])
    finally:
        monitor = release_monitor(monitor, drain_thread, stop_drain, errors)
        if watchdog is not None:
            watchdog.stop.set()
        teardown(record, reservation, run_dir, proc, monitor, stderr_tail, pid, name, scope, vm, vm_created,
                 defined, scratch, iso, pins, started)
    return finish(record, reservation, run_dir, spec, case_id, key)


def teardown(record, reservation, run_dir, proc, monitor, stderr_tail, pid, name, scope, vm, vm_created, defined,
             scratch, iso, pins, started):
    steps = Steps()
    errors = record["host_errors"]
    result = {}
    steps.attempt("stop_launcher", lambda: stop_launcher(proc, scope, monitor, steps))
    if stderr_tail is not None:
        stderr_tail.join(timeout=10)
        result["launcher_stderr_bytes"] = stderr_tail.received
        if stderr_tail.is_alive():
            steps.errors["launcher_stderr"] = "stderr drain did not finish"
    if pid is None and proc is not None:
        pid = proc.pid
    result["qemu_absent"] = steps.attempt("qemu_absent", lambda: process_absent(pid, name), False)
    result["scope_absent"] = steps.attempt("scope_absent", lambda: scope_absent(scope), False)
    stopped = result["qemu_absent"] and result["scope_absent"]
    for serial, target, limit in (("console.log", "console.log", CONSOLE_LIMIT),
                                  ("channel.log", "channel.bin", CHANNEL_LIMIT)):
        key = serial.split(".")[0] + "_serial"
        if vm_created and os.path.lexists(vm / serial):
            facts = steps.attempt(f"copy_{key}", lambda s=serial, t=target, n=limit: copy_serial(vm / s, run_dir / t, n))
            record[key] = facts if facts is not None else {"complete": False, "bytes": None}
            if not stopped:
                record[key]["complete"] = False
        else:
            record[key] = {"complete": False, "bytes": None}
    if defined:
        steps.attempt("undefine", lambda: run(["virsh", "-c", "qemu:///session", "undefine", name], timeout=30))
    result["domain_absent"] = steps.attempt("domain_absent", lambda: domain_absent(name), False)
    if vm_created:
        if stopped and result["domain_absent"]:
            steps.attempt("remove_vm_dir", lambda: shutil.rmtree(vm))
        else:
            result["vm_dir_retained"] = "QEMU, its scope or domain not proven absent"
    result["vm_dir_absent"] = not os.path.lexists(vm)
    steps.attempt("remove_scratch", lambda: remove_owned(scratch))
    result["scratch_absent"] = not os.path.lexists(scratch)
    after = steps.attempt("iso_after", lambda: sha256_file(iso))
    result["iso_unchanged"] = after == pins["guest_iso"]["sha256"]
    if not result["iso_unchanged"]:
        errors.append("ISO digest changed or unreadable after the run")
    record["teardown"] = result
    record["step_errors"] = dict(steps.errors)
    missing = [k for k in validate.TEARDOWN_KEYS if result.get(k) is not True]
    if missing:
        errors.append("teardown incomplete: " + ", ".join(missing))
    record["total_seconds"] = round(time.monotonic() - started, 3)


def finish(record, reservation, run_dir, spec, case_id, key):
    """Write the host record, validate, and write the ledger outcome once."""
    verdict = None
    try:
        channel_path = run_dir / "channel.bin"
        channel = channel_path.read_bytes() if channel_path.exists() else b""
        verdict = validate.validate(record, channel, key, case_id)
    except Exception as error:  # A validator crash must still produce an outcome.
        record["host_errors"].append(f"validator: {type(error).__name__}: {error}"[:300])
    write_exclusive(run_dir / "host-record.json", record)
    if verdict is not None:
        write_exclusive(run_dir / "verdict.json", verdict)
    teardown_verified = all(record.get("teardown", {}).get(k) is True for k in validate.TEARDOWN_KEYS) \
        and not record.get("step_errors")
    outcome = {"teardown_verified": teardown_verified, "host_errors": list(record["host_errors"]),
               "validator_passes": bool(verdict and verdict["passes"]),
               "job_result": verdict["job_result"] if verdict else None,
               "permit": {k: record["permit"].get(k) for k in ("verified", "cont_sent", "cont_ack", "refused")}}
    reservation.record_outcome(spec, outcome)
    return {"case": case_id, "start_index": reservation.index, **outcome,
            "reasons": verdict["reasons"] if verdict else None}


def write_exclusive(path, doc):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(doc, indent=1, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    ledger.sync_dir(Path(path).parent)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--case", required=True, choices=["K1", "K2", "K3", "K4", "K5"])
    parser.add_argument("--preflight", action="store_true")
    options = parser.parse_args(argv)
    os.umask(0o077)
    if options.preflight:
        facts = preflight(options.case)
        print(json.dumps(facts, indent=1, sort_keys=True))
        return 0 if facts["ok"] else 1
    try:
        summary = start(options.case)
    except (HostError, clean.InputsError, ledger.LedgerRefusal, subprocess.SubprocessError, OSError) as error:
        print(json.dumps({"case": options.case, "refused": f"{type(error).__name__}: {error}"[:300]}))
        return 2
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0 if summary["validator_passes"] is True and summary["teardown_verified"] is True else 1


if __name__ == "__main__":
    sys.exit(main())
