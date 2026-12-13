#!/usr/bin/env python3
"""Run one disposable M0 guest and record only host-side evidence.

Usage (from the repository root, always under t3-build):
  t3-build python3 -I tests/actions/spike/harness/vm.py \
      --seed DIR --evidence DIR [--runtime 300] [--label NAME]

The seed directory becomes a read-only ISO the guest mounts at /mnt and runs
/mnt/check from. The guest gets two writable raw disks inside the VM
directory: vdb (the job's export contract, a tar of the workspace evidence)
and vdc (diagnostics). Everything the guest writes is guest telemetry; this
script records which host observations exist and labels each source.

Contract: one VM at a time; every launch path is a regular file directly
inside a freshly created VM directory; --runtime plus the boot and wait
allowances stays within the 1800 s job budget; the QEMU process must be
found in its own systemd scope with the plan's CPU, memory, swap and task
limits, below a parent slice that limits I/O on the device holding the VM
disks. Those limits are read after QEMU starts, so they are not proof of
enforcement before the guest ran, and host memory accounting cannot
classify an out-of-memory event inside the guest.

Evidence collection and every teardown step run independently: a failure
in one is recorded and the next is still attempted. The VM directory is
removed only after the process, scope, cgroup and domain are proven
absent. record.json lists every failure and every incomplete step; the
script exits non-zero when anything failed or could not be proven.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import time

# Isolated Python omits the script directory from its import path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from case_args import NAME as LABEL  # noqa: E402

ISO = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions/archlinux-2026.12.01-x86_64.iso")
ISO_SHA256 = "f8afaefe7db7f33017f6b510526f565867b4482977c68e8b2d3b6471f274f468"
ISO_UUID = "2026-12-01-16-10-24-00"
VM_ROOT = Path("/mnt/SSD_NVME_4TB/Development/VMs")
QEMU = "/usr/bin/qemu-system-x86_64"
PROC = Path("/proc")
CGROUP_ROOT = Path("/sys/fs/cgroup")
SYS_BLOCK = Path("/sys/dev/block")
MOUNTINFO = Path("/proc/self/mountinfo")
SLICE = "t3build.slice"
EXPECTED_CGROUP = {
    "cpu.max": "200000 100000",
    "memory.max": "4294967296",
    "memory.swap.max": "0",
    "pids.max": "512",
}
OUT_BYTES = 256 * 1024 * 1024
DIAG_BYTES = 256 * 1024 * 1024
REPORT_PREFIX = b"GP-M0-GUEST-REPORT"

JOB_BUDGET = 1800
BOOT_ALLOWANCE = 30
WAIT_GRACE = 5
MAX_RUNTIME = JOB_BUDGET - BOOT_ALLOWANCE - WAIT_GRACE
PIDFILE_SECONDS = 20

SERIAL_KEEP = 4 * 1024 * 1024
SERIAL_HASH_LIMIT = 64 * 1024 * 1024
REPORT_LINES_MAX = 64
REPORT_LINE_BYTES = 512
LAUNCHER_TAIL = 2000

TAR_MEMBERS_MAX = 10000
TAR_MEMBER_BYTES = OUT_BYTES
TAR_TOTAL_BYTES = OUT_BYTES
TAR_NAME_BYTES = 1024
TAR_COMPONENT_BYTES = 255
TAR_DEPTH = 32


class ArchiveRefused(Exception):
    """The archive broke a size, count or path bound; extraction stopped."""


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args, timeout=60, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=timeout)


def validate_options(runtime, label):
    """Return a refusal message for runtime or label, or None when both are in bounds."""
    if not LABEL.fullmatch(label):
        return f"label {label!r} must match {LABEL.pattern}"
    if not 0 < runtime <= MAX_RUNTIME:
        return (f"runtime {runtime} must be 1-{MAX_RUNTIME} s so that it plus the {BOOT_ALLOWANCE} s boot "
                f"and {WAIT_GRACE} s wait allowances stays within the {JOB_BUDGET} s job budget")
    return None


def create_owned_dir(root, name):
    """Create root/name, refusing a symlinked root, a name that is not one component, or an existing entry."""
    if os.path.realpath(root) != str(root):
        raise RuntimeError(f"VM root {root} is not a real directory path")
    if "/" in name or "\0" in name or name in ("", ".", "..") or len(name.encode()) > 255:
        raise RuntimeError(f"VM name {name!r} is not a single safe path component")
    path = root / name
    path.mkdir(mode=0o700)
    if os.path.realpath(path) != str(path) or not stat.S_ISDIR(os.lstat(path).st_mode):
        raise RuntimeError(f"VM directory {path} is not a real directory")
    return path


def create_file(path):
    """Open a new file for writing; refuses existing entries and symlinks."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(fd, "wb")


def launch_paths(qemu_args):
    """Every host path the QEMU command line opens, with its role."""
    paths = []
    for flag, value in zip(qemu_args, qemu_args[1:]):
        if flag in ("-kernel", "-initrd", "-pidfile"):
            paths.append((flag, value))
        elif flag == "-serial":
            if not value.startswith("file:"):
                raise RuntimeError(f"serial {value!r} is not a file")
            paths.append((flag, value[5:]))
        elif flag == "-drive":
            files = [part[5:] for part in value.split(",") if part.startswith("file=")]
            if len(files) != 1:
                raise RuntimeError(f"drive {value!r} must name exactly one file")
            paths.append((flag, files[0]))
    return paths


def check_launch_paths(vm, qemu_args, iso=None, created_later=("qemu.pid", "serial.log")):
    """Return problems with the launch paths: each must be the ISO or a regular file directly inside vm.

    Files QEMU creates itself (pidfile, serial log) must not exist yet, so a
    planted symlink cannot redirect them.
    """
    iso = ISO if iso is None else iso
    problems = []
    for flag, raw in launch_paths(qemu_args):
        path = Path(raw)
        if path == iso and flag == "-drive":
            continue
        if path.parent != vm or os.path.normpath(raw) != raw:
            problems.append(f"{flag} {raw} is not directly inside {vm}")
            continue
        if path.name in created_later:
            if os.path.lexists(path):
                problems.append(f"{flag} {raw} already exists before launch")
            continue
        try:
            mode = os.lstat(path).st_mode
        except OSError as error:
            problems.append(f"{flag} {raw}: {error}")
            continue
        if not stat.S_ISREG(mode):
            problems.append(f"{flag} {raw} is not a regular file")
    if os.path.realpath(vm) != str(vm):
        problems.append(f"{vm} passes through a symlink")
    return problems


def check_vm_tree(vm):
    """Return entries inside vm that are not regular files (symlinks, devices, directories)."""
    return [str(entry) for entry in vm.iterdir() if not stat.S_ISREG(os.lstat(entry).st_mode)]


def read_cgroup(pid):
    line = next(l for l in (PROC / str(pid) / "cgroup").read_text().splitlines() if l.startswith("0::"))
    group = CGROUP_ROOT / line[3:].lstrip("/")
    values = {key: (group / key).read_text().strip() for key in EXPECTED_CGROUP}
    return str(group), values


def slice_dir(uid=None):
    uid = os.getuid() if uid is None else uid
    return CGROUP_ROOT / f"user.slice/user-{uid}.slice/user@{uid}.service" / SLICE


def unescape_mount(field):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def block_rdev(path):
    """Return (major, minor) of a block device node, or None if path is not one."""
    info = os.stat(path)
    return (os.major(info.st_rdev), os.minor(info.st_rdev)) if stat.S_ISBLK(info.st_mode) else None


def storage_device(path):
    """Return 'MAJ:MIN' of the whole disk holding path, which is what io.max accepts.

    Uses the mount's device number, or for filesystems with anonymous device
    numbers (btrfs) the mount source node. Raises when no block device can be
    identified, so a missing I/O limit is never assumed away.
    """
    real = os.path.realpath(path)
    best = None
    for line in MOUNTINFO.read_text().splitlines():
        fields = line.split(" ")
        sep = fields.index("-")
        point = unescape_mount(fields[4])
        if real == point or real.startswith(point.rstrip("/") + "/"):
            if best is None or len(point) > len(best[0]):
                best = (point, fields[2], unescape_mount(fields[sep + 2]))
    if best is None:
        raise RuntimeError(f"no mount found for {real}")
    _, number, source = best
    major, minor = (int(x) for x in number.split(":"))
    if major == 0:
        rdev = block_rdev(source) if source.startswith("/dev/") else None
        if rdev is None:
            raise RuntimeError(f"mount source {source!r} for {real} is not a block device")
        major, minor = rdev
    node = SYS_BLOCK / f"{major}:{minor}"
    if not node.exists():
        raise RuntimeError(f"no block device {major}:{minor} for {real}")
    if (node / "partition").exists():
        return (Path(os.path.realpath(node)).parent / "dev").read_text().strip()
    return f"{major}:{minor}"


def io_limit(io_max_text, device):
    """Return the io.max limits for device when at least one is finite, else None."""
    for line in io_max_text.splitlines():
        parts = line.split()
        if parts and parts[0] == device:
            limits = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
            if any(value != "max" for value in limits.values()):
                return limits
    return None


def check_enforcement(pid, scope, vm, uid=None):
    """Read the QEMU process's actual cgroup and its parent's I/O limit.

    Returns (observations, problems); any problem means enforcement is not shown.
    """
    problems = []
    exe = os.readlink(PROC / str(pid) / "exe")
    group, values = read_cgroup(pid)
    parent = slice_dir(uid)
    cmdline = [a.decode(errors="replace") for a in (PROC / str(pid) / "cmdline").read_bytes()[:65536].split(b"\0") if a]
    observed = {"pid": pid, "exe": exe, "cgroup": group, "limits": values, "cmdline": cmdline}
    if exe != QEMU:
        problems.append(f"qemu exe {exe}")
    if values != EXPECTED_CGROUP:
        problems.append(f"cgroup limits {values}")
    if group != str(parent / scope):
        problems.append(f"cgroup path {group} is not {parent / scope}")
    try:
        device = storage_device(vm)
        io_text = (parent / "io.max").read_text()
        observed["slice"] = {"io.max": io_text.strip(), "memory.max": (parent / "memory.max").read_text().strip(),
                             "vm_disk_device": device}
        if io_limit(io_text, device) is None:
            problems.append(f"no finite io.max limit for VM disk device {device} on {parent}")
    except (OSError, RuntimeError, ValueError) as error:
        problems.append(f"I/O enforcement for the VM disk not shown: {type(error).__name__}: {error}")
    return observed, problems


def read_pidfile(path):
    """Return the PID in path, or None when the file is absent or not yet complete."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as handle:
        text = handle.read(32).strip()
    return int(text) if re.fullmatch(rb"[1-9][0-9]{0,9}", text) else None


class ReportScanner:
    """Find report lines in a byte stream while holding at most one partial line."""

    def __init__(self):
        self.buf = b""
        self.base = 0
        self.lines = []
        self.truncated = False

    def feed(self, block, final=False):
        data = self.buf + block
        pos = 0
        while True:
            index = data.find(REPORT_PREFIX, pos)
            if index == -1:
                keep = max(pos, len(data) - len(REPORT_PREFIX) + 1)
                break
            end = data.find(b"\n", index, index + REPORT_LINE_BYTES)
            if end == -1 and len(data) - index < REPORT_LINE_BYTES and not final:
                keep = index
                break
            stop = end if end != -1 else min(len(data), index + REPORT_LINE_BYTES)
            if len(self.lines) < REPORT_LINES_MAX:
                self.lines.append({"offset": self.base + index,
                                   "line": data[index:stop].decode(errors="replace").strip()})
            else:
                self.truncated = True
            pos = index + 1
        self.base += keep
        self.buf = data[keep:]


def collect_serial(serial, dest):
    """Copy at most SERIAL_KEEP bytes of the serial log, hash up to SERIAL_HASH_LIMIT, scan report lines.

    Returns (summary, problem); problem is set when the log exceeded the
    hash limit, in which case sha256 covers only the first hashed_bytes.
    """
    fd = os.open(serial, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source, create_file(dest) as kept:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise RuntimeError(f"{serial} is not a regular file")
        digest = hashlib.sha256()
        scanner = ReportScanner()
        hashed = retained = 0
        while hashed < SERIAL_HASH_LIMIT:
            block = source.read(min(1 << 20, SERIAL_HASH_LIMIT - hashed))
            if not block:
                break
            digest.update(block)
            scanner.feed(block)
            hashed += len(block)
            if retained < SERIAL_KEEP:
                kept.write(block[:SERIAL_KEEP - retained])
                retained = min(SERIAL_KEEP, retained + len(block))
        more = bool(source.read(1))
        scanner.feed(b"", final=True)
    summary = {"bytes": hashed, "sha256": digest.hexdigest(), "hashed_bytes": hashed,
               "retained_bytes": retained, "hash_complete": not more,
               "report_lines": scanner.lines, "report_lines_truncated": scanner.truncated}
    if more:
        summary["bytes"] = None
        summary["sha256_prefix"] = summary.pop("sha256")
        return summary, f"serial log exceeds {SERIAL_HASH_LIMIT} bytes; only a prefix was hashed"
    return summary, None


def check_member_name(name):
    raw = name.encode(errors="surrogateescape")
    parts = PurePosixPath(name).parts
    if (len(raw) > TAR_NAME_BYTES or len(parts) > TAR_DEPTH
            or any(len(part.encode(errors="surrogateescape")) > TAR_COMPONENT_BYTES for part in parts)):
        raise ArchiveRefused(f"member name {name[:80]!r} exceeds {TAR_NAME_BYTES} bytes, "
                             f"{TAR_DEPTH} components or {TAR_COMPONENT_BYTES} bytes per component")


def safe_extract(image, target):
    """Extract an untrusted tar from a raw disk; refuse links and escapes and bound its size.

    Links, devices and FIFOs are listed as refused and never extracted. A path
    that escapes target raises tarfile.FilterError; a broken count, size or
    name bound raises ArchiveRefused. Either exception carries .members, the
    entries handled before it. An unreadable tar returns an "error" entry.
    """
    members = []
    total = count = 0
    try:
        with tarfile.open(image, "r:") as archive:
            for member in archive:
                count += 1
                if count > TAR_MEMBERS_MAX:
                    raise ArchiveRefused(f"more than {TAR_MEMBERS_MAX} members")
                check_member_name(member.name)
                if not (member.isfile() or member.isdir()):
                    members.append({"name": member.name, "refused": "not a regular file or directory"})
                    continue
                if member.isfile():
                    if member.size > TAR_MEMBER_BYTES or total + member.size > TAR_TOTAL_BYTES:
                        raise ArchiveRefused(f"member {member.name[:80]!r} of {member.size} bytes exceeds "
                                             f"{TAR_MEMBER_BYTES} per member or {TAR_TOTAL_BYTES} in total")
                    total += member.size
                archive.extract(member, target, filter="data")
                if member.isfile():
                    members.append({"name": member.name, "size": member.size,
                                    "sha256": sha256_file(target / member.name)})
    except tarfile.ReadError as error:
        result = {"error": f"no readable tar: {error}"}
        if members:
            result["members"] = members
        return result
    except (ArchiveRefused, tarfile.FilterError) as error:
        error.members = members
        raise
    return {"members": members}


def launcher_tail(path, limit=LAUNCHER_TAIL):
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - limit))
        return {"bytes": size, "tail": handle.read(limit).decode(errors="replace")}


def pgrep_pattern(name):
    """Extended regex matching the literal VM name; '.' is the only special character LABEL allows."""
    return name.replace(".", "[.]")


def process_absent(pid, name):
    """True only when the PID (if known) is gone and no process names this VM; raises when inconclusive."""
    if pid is not None and (PROC / str(pid)).exists():
        return False
    result = run(["pgrep", "-f", "--", pgrep_pattern(name)], check=False, timeout=10)
    if result.returncode == 0:
        return False
    if result.returncode == 1 and not result.stdout.strip():
        return True
    raise RuntimeError(f"pgrep inconclusive: exit {result.returncode} {result.stderr.strip()[:200]!r}")


def scope_absent(scope):
    """An inactive scope can still be loaded until systemd collects it."""
    result = run(["systemctl", "--user", "show", "--property=LoadState,ActiveState", "--", scope],
                 check=False, timeout=15)
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if result.returncode != 0 or "LoadState" not in props or "ActiveState" not in props:
        raise RuntimeError(f"scope query inconclusive: exit {result.returncode} {result.stderr.strip()[:200]!r}")
    return props["LoadState"] == "not-found" and props["ActiveState"] == "inactive"


def domain_absent(name):
    """True when libvirt lists no domain with this name; raises when the listing failed."""
    result = run(["virsh", "-c", "qemu:///session", "list", "--all", "--name"], check=False, timeout=30)
    if result.returncode != 0:
        raise RuntimeError(f"domain listing failed: exit {result.returncode} {result.stderr.strip()[:200]!r}")
    return name not in result.stdout.split()


class Steps:
    """Run named steps independently, keeping each error instead of stopping."""

    def __init__(self):
        self.errors = {}

    def attempt(self, step, action, default=None):
        try:
            return action()
        except Exception as error:  # Each step is isolated; the error is kept for the record.
            self.errors[step] = f"{type(error).__name__}: {error}"
            return default


def stop_launcher(proc, scope, steps):
    if proc is None or proc.poll() is not None:
        return
    steps.attempt("stop_scope", lambda: run(["systemctl", "--user", "stop", "--", scope], check=False, timeout=30))
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    steps.attempt("kill_launcher", lambda: proc.send_signal(signal.SIGKILL))
    steps.attempt("wait_launcher", lambda: proc.wait(timeout=10))


def collect_evidence(vm, evidence, record, steps):
    """Copy bounded host-side evidence out of vm; each source is collected independently."""
    host = record["host"]
    problems = []
    serial = vm / "serial.log"
    if os.path.lexists(serial):
        result = steps.attempt("collect_serial", lambda: collect_serial(serial, evidence / "serial.log"))
        if result is not None:
            host["serial"], problem = result
            if problem:
                problems.append(problem)
    else:
        problems.append("serial log missing")
    for image, label in (("out.img", "export"), ("diag.img", "diagnostics")):
        path = vm / image
        if not os.path.lexists(path):
            problems.append(f"{label} disk missing")
            continue
        steps.attempt(f"hash_{label}", lambda: host.__setitem__(f"{label}_disk_sha256", sha256_file(path)))
        target = evidence / label

        def extract(path=path, target=target, label=label):
            target.mkdir()
            try:
                result = safe_extract(path, target)
            except (ArchiveRefused, tarfile.FilterError) as error:
                record["guest_telemetry"][label] = {"error": f"{type(error).__name__}: {error}",
                                                    "incomplete": True, "members": getattr(error, "members", [])}
                raise
            record["guest_telemetry"][label] = result
            if "error" in result:
                result["incomplete"] = True
                raise ArchiveRefused(result["error"])
        steps.attempt(f"extract_{label}", extract)
    return problems


def finish(ctx, steps):
    """Stop, collect, verify and clean up; every step is attempted even after earlier failures."""
    record, host, failures = ctx["record"], ctx["record"]["host"], ctx["failures"]
    vm, name, scope, proc = ctx["vm"], ctx["name"], ctx["scope"], ctx["proc"]
    teardown = {}
    steps.attempt("stop_launcher", lambda: stop_launcher(proc, scope, steps))
    if ctx.get("launcher_log") and os.path.exists(ctx["launcher_log"]):
        teardown["launcher_output"] = steps.attempt("launcher_output", lambda: launcher_tail(ctx["launcher_log"]))
    pid = host.get("qemu", {}).get("pid")
    if pid is None and proc is not None:
        teardown["pid_source"] = "launcher (pidfile never read)"
        pid = proc.pid
    group = Path(host.get("qemu", {}).get("cgroup") or slice_dir() / scope)
    teardown["qemu_absent"] = steps.attempt("qemu_absent", lambda: process_absent(pid, name), False)
    teardown["scope_absent"] = steps.attempt("scope_absent", lambda: scope_absent(scope), False)
    teardown["cgroup_absent"] = steps.attempt("cgroup_absent", lambda: not group.exists(), False)
    stopped = teardown["qemu_absent"] and teardown["scope_absent"] and teardown["cgroup_absent"]
    collection = []
    if ctx.get("vm_created"):
        if not stopped:
            collection.append("evidence read while QEMU may still run")
        collection.extend(collect_evidence(vm, ctx["evidence"], record, steps))
        failures.extend(collection)
    if ctx.get("defined"):
        steps.attempt("undefine", lambda: run(["virsh", "-c", "qemu:///session", "undefine", name],
                                              check=True, timeout=30))
    teardown["domain_absent"] = steps.attempt("domain_absent", lambda: domain_absent(name), False)
    if ctx.get("vm_created"):
        if stopped and teardown["domain_absent"]:
            steps.attempt("remove_vm_dir", lambda: shutil.rmtree(vm))
        else:
            teardown["vm_dir_retained"] = "QEMU, its scope, cgroup or domain not proven absent"
    teardown["vm_dir_absent"] = not os.path.lexists(vm)
    host["teardown"] = teardown
    checks = ("qemu_absent", "scope_absent", "cgroup_absent", "domain_absent", "vm_dir_absent")
    if not all(teardown[k] for k in checks):
        failures.append("teardown incomplete: " + ", ".join(k for k in checks if not teardown[k]))
    if steps.errors:
        failures.extend(f"{step}: {error}" for step, error in steps.errors.items())
    record["step_errors"] = dict(steps.errors)
    record["incomplete"] = (sorted(set(steps.errors) | {k for k in checks if not teardown[k]})
                            + [f"collection: {problem}" for problem in collection])
    record["complete"] = not record["incomplete"]
    host["total_seconds"] = round(time.monotonic() - ctx["started"], 3)
    record["failures"] = failures
    try:
        with create_file(ctx["evidence"] / "record.json") as handle:
            handle.write((json.dumps(record, indent=2) + "\n").encode())
    except Exception as error:  # The summary line below must still report the run.
        failures.append(f"record.json not written: {type(error).__name__}: {error}")


def launch(ctx, options):
    record, host, failures = ctx["record"], ctx["record"]["host"], ctx["failures"]
    name, scope = ctx["name"], ctx["scope"]
    if sha256_file(ISO) != ISO_SHA256:
        raise RuntimeError("ISO digest mismatch")
    host["iso_sha256"] = ISO_SHA256
    vm = create_owned_dir(VM_ROOT, name)
    ctx["vm_created"] = True
    kernel, initrd = vm / "vmlinuz-linux", vm / "initramfs-linux.img"
    for member, target in (("arch/boot/x86_64/vmlinuz-linux", kernel),
                           ("arch/boot/x86_64/initramfs-linux.img", initrd)):
        with create_file(target) as handle:
            subprocess.run(["bsdtar", "-xOf", str(ISO), member], stdout=handle, stderr=subprocess.DEVNULL,
                           check=True, timeout=120)
    run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", str(vm / "seed.iso"), str(options.seed)], timeout=300)
    host["seed_iso_sha256"] = sha256_file(vm / "seed.iso")
    for image, size in (("out.img", OUT_BYTES), ("diag.img", DIAG_BYTES)):
        with create_file(vm / image) as handle:
            handle.truncate(size)
    append = (f"cow_spacesize=1G archisobasedir=arch archisosearchuuid={ISO_UUID} "
              "console=ttyS0,115200 panic=3 "
              'systemd.run="/usr/bin/mount -o ro /dev/vda /mnt" '
              'systemd.run="/bin/bash /mnt/check" '
              "systemd.run_success_action=poweroff systemd.run_failure_action=poweroff")
    xml = vm / "domain.xml"
    with create_file(xml) as handle:
        handle.write(domain_xml(name, vm, kernel, initrd, append).encode())
    run(["virsh", "-c", "qemu:///session", "define", "--validate", str(xml)])
    ctx["defined"] = True
    check = run(["t3-vm-check", "--connect", "qemu:///session", name], check=False)
    host["t3_vm_check"] = {"exit": check.returncode, "output": check.stdout.strip().splitlines()}
    if check.returncode != 0 or " OFF" in check.stdout:
        raise RuntimeError("t3-vm-check rejected the domain paths")

    qemu_args = qemu_command(name, vm, kernel, initrd, append)
    problems = check_launch_paths(vm, qemu_args) + check_vm_tree(vm)
    if problems:
        raise RuntimeError("launch paths outside the owned VM directory: " + "; ".join(problems))
    runtime = options.runtime + BOOT_ALLOWANCE
    scope_args = ["systemd-run", "--user", "--quiet", "--collect", "--scope", f"--unit={scope}",
                  f"--slice={SLICE}", "-p", "CPUQuota=200%", "-p", "TasksMax=512",
                  "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0", "-p", f"RuntimeMaxSec={runtime}",
                  "-p", "TimeoutStopSec=3s", "-p", "OOMPolicy=kill"]
    host["qemu_argv"] = qemu_args
    # Launcher output goes to a host file, not a pipe nobody reads while
    # waiting, so a chatty launcher cannot block on a full pipe buffer.
    ctx["launcher_log"] = vm / "launcher.log"
    with create_file(ctx["launcher_log"]) as log:
        ctx["proc"] = proc = subprocess.Popen(scope_args + qemu_args, stdin=subprocess.DEVNULL,
                                              stdout=log, stderr=log)
    launched = time.monotonic()
    pid = None
    while time.monotonic() - launched < PIDFILE_SECONDS:
        pid = read_pidfile(vm / "qemu.pid")
        if pid is not None or proc.poll() is not None:
            break
        time.sleep(0.05)
    if pid is None:
        raise RuntimeError("QEMU did not write its pidfile")
    host["qemu"] = {"pid": pid}
    observed, problems = check_enforcement(pid, scope, vm)
    observed["pidfile_seconds_after_launch"] = round(time.monotonic() - launched, 3)
    host["slice"] = observed.pop("slice", {})
    host["qemu"] = observed
    if not any(arg == name for arg in observed["cmdline"]):
        problems.append("pidfile process does not carry this VM name")
    if problems:
        raise RuntimeError("host enforcement missing: " + "; ".join(problems))
    host["enforcement_verified_seconds_after_launch"] = round(time.monotonic() - launched, 3)
    try:
        proc.wait(timeout=runtime + WAIT_GRACE)
        host["timed_out"] = False
    except subprocess.TimeoutExpired:
        host["timed_out"] = True
        failures.append("guest exceeded its runtime")
    host["qemu_exit"] = proc.returncode
    host["wall_seconds"] = round(time.monotonic() - launched, 3)


def qemu_command(name, vm, kernel, initrd, append):
    return [
        QEMU, "-name", name, "-display", "none", "-monitor", "none", "-no-reboot", "-nic", "none",
        "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "3584",
        "-serial", f"file:{vm / 'serial.log'}", "-pidfile", str(vm / "qemu.pid"),
        "-kernel", str(kernel), "-initrd", str(initrd), "-append", append,
        "-drive", f"media=cdrom,if=ide,format=raw,readonly=on,file={ISO}",
        "-drive", f"if=virtio,format=raw,readonly=on,file={vm / 'seed.iso'}",
        "-drive", f"if=virtio,format=raw,file={vm / 'out.img'}",
        "-drive", f"if=virtio,format=raw,file={vm / 'diag.img'}",
    ]


def domain_xml(name, vm, kernel, initrd, append):
    disks = [
        ("cdrom", "sda", "sata", str(ISO), True),
        ("disk", "vda", "virtio", str(vm / "seed.iso"), True),
        ("disk", "vdb", "virtio", str(vm / "out.img"), False),
        ("disk", "vdc", "virtio", str(vm / "diag.img"), False),
    ]
    disk_xml = "".join(
        f"<disk type='file' device='{device}'><driver name='qemu' type='raw'/>"
        f"<source file='{path}'/><target dev='{dev}' bus='{bus}'/>"
        + ("<readonly/>" if readonly else "") + "</disk>"
        for device, dev, bus, path, readonly in disks)
    cmdline = append.replace("&", "&amp;").replace("'", "&apos;").replace('"', "&quot;")
    return (f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>3584</memory>"
            f"<vcpu>2</vcpu><os><type arch='x86_64' machine='q35'>hvm</type>"
            f"<kernel>{kernel}</kernel><initrd>{initrd}</initrd><cmdline>{cmdline}</cmdline></os>"
            f"<cpu mode='host-passthrough'/><on_reboot>destroy</on_reboot>"
            f"<devices>{disk_xml}<serial type='file'><source path='{vm / 'serial.log'}'/>"
            f"<target port='0'/></serial></devices></domain>")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--runtime", type=int, default=300)
    parser.add_argument("--label", default="guest")
    options = parser.parse_args(argv)
    if not os.environ.get("TMPDIR", "").startswith("/mnt/SSD_NVME_4TB/Development/"):
        sys.exit("refusing to run outside t3-build")
    refusal = validate_options(options.runtime, options.label)
    if refusal:
        sys.exit(refusal)
    other = run(["pgrep", "-f", "^" + QEMU + " -name gp-m0-"], check=False, timeout=10)
    if other.returncode != 1:
        sys.exit("another M0 guest is running, or the check was inconclusive; M0 runs one VM at a time")
    # Emulators owned by other sessions are deliberately not listed: their
    # names identify unrelated work and the M0 limits do not depend on them.

    name = f"gp-m0-{options.label}-{secrets.token_hex(4)}"
    evidence = options.evidence
    evidence.mkdir(parents=True, exist_ok=False)
    record = {"name": name, "label": options.label, "host": {}, "guest_telemetry": {},
              "classification": {
                  "host": "independent: QEMU process, cgroup, exit status, timing, byte positions and hashes of host-owned files",
                  "guest_telemetry": "written by the guest after boot; not independent evidence of any step",
                  "limits": "read after QEMU started: no proof of enforcement before the guest ran, and host "
                            "memory accounting does not show whether a task or the guest ran out of memory"}}
    ctx = {"name": name, "scope": f"{name}.scope", "vm": VM_ROOT / name, "evidence": evidence,
           "record": record, "failures": [], "proc": None, "started": time.monotonic()}
    steps = Steps()
    try:
        launch(ctx, options)
    except Exception as error:  # Teardown below must run for every failure.
        ctx["failures"].append(f"{type(error).__name__}: {error}")
    finally:
        finish(ctx, steps)
    host, failures = record["host"], ctx["failures"]
    print(json.dumps({"name": name, "failures": failures, "complete": record.get("complete"),
                      "qemu_exit": host.get("qemu_exit"), "wall": host.get("wall_seconds"),
                      "reports": host.get("serial", {}).get("report_lines")}))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
