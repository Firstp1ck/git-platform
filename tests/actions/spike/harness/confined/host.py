"""Confined prototype host harness: one fresh offline KVM guest per call.

Builds the seed (re-checking every pinned digest and building gp-enter and
svc from source), starts QEMU paused (-S) inside a t3build.slice scope,
verifies the real QEMU process limits, devices and storage, and only then
sends the HMP 'cont' permit over the monitor's stdin pipe. It waits for the
guest to power off within a deadline, copies both serial files to a private
evidence directory and verifies teardown in every path.

Must run under t3-build. Never calls the legacy vm.py. Writes no files in
Git; the curated summary is made later by validate.py.

  t3-build python3 -IB host.py --case K1 --label trial-K1 --evidence DIR
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import subprocess
import sys
import threading
import time

HERE = Path(__file__).resolve().parent
FIXTURE = HERE / "fixture"
CACHE = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions")
VM_ROOT = Path("/mnt/SSD_NVME_4TB/Development/VMs")
DEVELOPMENT = "/mnt/SSD_NVME_4TB/Development/"
EXPECTED_SOURCE = "/dev/nvme0n1p1"
QEMU = "/usr/bin/qemu-system-x86_64"
SLICE_DIR = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/t3build.slice")
ISO_UUID = "2026-12-01-16-10-24-00"
PREFIX = "gp-cf-"
JOB_DISK_BYTES = 8 * 1024 * 1024 * 1024
SERIAL_COPY_BYTES = 4 * 1024 * 1024
SETUP_MARGIN = 300
MONITOR_TIMEOUT = 10
SEED_FILES = ("supervisor.py", "records.py", "policy.py", "gp-broker")


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args, timeout=60, check=True, env=None, cwd=None):
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=timeout, env=env, cwd=cwd)


def seed_package_name(path):
    return Path(path).name.replace(":", "_")


def build_seed(case_id, seed, scratch, run_id, key):
    """Populate the seed directory. Returns facts for the host record."""
    pins = json.loads((FIXTURE / "pins.json").read_text())
    cases = json.loads((FIXTURE / "cases.json").read_text())
    profile = json.loads((FIXTURE / "profile.json").read_text())
    case = cases["cases"][case_id]
    facts = {"inputs": {}}
    iso = CACHE / pins["guest_iso"]["path"]
    if sha256_file(iso) != pins["guest_iso"]["sha256"]:
        raise RuntimeError("ISO digest mismatch")
    facts["inputs"]["iso"] = pins["guest_iso"]["sha256"]
    (seed / "packages").mkdir(parents=True)
    packages = {}
    for rel, digest in sorted(pins["guest_packages"].items()):
        actual = sha256_file(CACHE / rel)
        if actual != digest:
            raise RuntimeError(f"package digest mismatch {rel}")
        name = seed_package_name(rel)
        shutil.copyfile(CACHE / rel, seed / "packages" / name)
        packages[name] = digest
    facts["inputs"]["packages"] = packages

    gocache = scratch / "gocache"
    svc_out = scratch / "svc"
    env = {"PATH": "/usr/bin", "HOME": str(scratch), "GOCACHE": str(gocache), "GOPATH": str(scratch / "gopath"),
           "GOTOOLCHAIN": "local", "GOPROXY": "off", "GOFLAGS": "-mod=mod", "CGO_ENABLED": "0",
           "TMPDIR": str(scratch)}
    run(["go", "build", "-trimpath", "-buildvcs=false", "-ldflags=-s -w -buildid=", "-o", str(svc_out), "."],
        timeout=300, env=env, cwd=FIXTURE / "svc")
    if sha256_file(svc_out) != pins["svc"]["sha256"]:
        raise RuntimeError("svc build is not the pinned reproducible binary")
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
    shutil.copytree(FIXTURE / "steps", seed / "steps")
    by_id = {step["id"]: step for step in case["plan"]}
    plan = {"run_id": run_id, "case": case_id, "packages": packages,
            "steps": [by_id[sid] for sid in case["supervisor_launch"]],
            "job_wall_seconds": profile["budgets"]["job_wall_seconds"],
            "step_timeout_seconds": profile["budgets"]["step_default_timeout_seconds"]}
    (seed / "plan.json").write_text(json.dumps(plan, indent=1, sort_keys=True) + "\n")
    (seed / "run.key").write_text(key.hex() + "\n")
    facts["plan_sha256"] = sha256_file(seed / "plan.json")
    facts["steps"] = {p.name: sha256_file(p) for p in sorted((seed / "steps").iterdir())}
    return facts, case, profile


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


class Monitor:
    """HMP over QEMU's stdin/stdout pipes; no socket exists."""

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
                    self.buffer = (self.buffer + chunk)[-65536:]


def storage_facts(path):
    source = run(["findmnt", "-no", "SOURCE", "-T", str(path)]).stdout.strip()
    return re.sub(r"\[.*\]$", "", source)


def parent_disk_majmin(partition):
    name = Path(partition).name
    parent = Path(os.path.realpath(f"/sys/class/block/{name}")).parent.name
    return (Path("/sys/class/block") / parent / "dev").read_text().strip()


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
    for refused in ("-netdev", "virtio-net", "-virtfs", "-fsdev", "-qmp", "-vnc", "-spice", "socket", "-incoming"):
        if refused in joined:
            problems.append(f"refused {refused}")
    drives = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-drive"]
    writable = [d for d in drives if "readonly=on" not in d]
    if len(drives) != 3 or writable != [f"if=virtio,format=raw,file={vm / 'job.img'}"]:
        problems.append(f"drives {drives}")
    if f"file={iso}" not in " ".join(drives) or f"file={vm / 'seed.iso'}" not in " ".join(drives):
        problems.append("ISO or seed drive missing")
    serials = [argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-serial"]
    if serials != [f"file:{vm / 'console.log'}", f"file:{vm / 'channel.log'}"]:
        problems.append(f"serials {serials}")
    return problems


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    options = parser.parse_args()
    if not re.fullmatch(r"(dev-[0-9]{2}|trial-K[1-5]|repeat-K[1-5])", options.label):
        sys.exit("label must be dev-NN, trial-KN or repeat-KN")
    if not os.environ.get("TMPDIR", "").startswith(DEVELOPMENT):
        sys.exit("refusing to run outside t3-build")
    if run(["pgrep", "-f", f"^{QEMU} -name {PREFIX}"], check=False).stdout.strip():
        sys.exit("another confined guest is running; one VM at a time")

    name = f"{PREFIX}{options.label.lower()}-{secrets.token_hex(4)}"
    vm = VM_ROOT / name
    evidence = options.evidence
    evidence.mkdir(parents=True, exist_ok=False)
    scratch = Path(run(["mktemp", "-d", "-p", os.environ["TMPDIR"], "gp-cf.XXXXXXXX"]).stdout.strip())
    run_id = secrets.token_hex(16)
    key = secrets.token_bytes(32)
    record = {"format": "confined.host-record 1", "case": options.case, "label": options.label,
              "run_id": run_id, "vm_name_digest": hashlib.sha256(name.encode()).hexdigest()[:16],
              "checks": {}, "permit": {"verified": False, "cont_sent": False}, "failures": []}
    checks, failures = record["checks"], record["failures"]
    proc, scope, defined = None, f"{name}.scope", False
    stop_drain = threading.Event()
    started = time.monotonic()
    try:
        seed = scratch / "seed"
        seed.mkdir()
        facts, case, profile = build_seed(options.case, seed, scratch, run_id, key)
        record["seed"] = facts
        expect = dict(profile["host_checks"][0]["expect"])
        expect.pop("slice")
        expect.update(case.get("host_expect_override", {}))
        record["host_expect"] = expect
        iso = CACHE / json.loads((FIXTURE / "pins.json").read_text())["guest_iso"]["path"]

        vm.mkdir(parents=True)
        kernel, initrd = vm / "vmlinuz-linux", vm / "initramfs-linux.img"
        for member, target in (("arch/boot/x86_64/vmlinuz-linux", kernel),
                               ("arch/boot/x86_64/initramfs-linux.img", initrd)):
            with open(target, "wb") as handle:
                subprocess.run(["bsdtar", "-xOf", str(iso), member], stdout=handle, check=True, timeout=120)
        run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", str(vm / "seed.iso"), str(seed)], timeout=300)
        record["seed"]["iso_sha256"] = sha256_file(vm / "seed.iso")
        with open(vm / "job.img", "wb") as handle:
            handle.truncate(JOB_DISK_BYTES)
        for serial in ("console.log", "channel.log"):
            (vm / serial).touch()

        xml = vm / "domain.xml"
        xml.write_text(domain_xml(name, vm, iso))
        run(["virsh", "-c", "qemu:///session", "define", "--validate", str(xml)])
        defined = True
        check = run(["t3-vm-check", "--connect", "qemu:///session", name], check=False)
        disk_rows = [line.split()[0] for line in check.stdout.splitlines()[1:] if line.strip()]
        checks["vm_check"] = {"exit": check.returncode, "classes": disk_rows,
                              "pass": check.returncode == 0 and disk_rows == ["dev"] * 3}
        if not checks["vm_check"]["pass"]:
            raise RuntimeError("t3-vm-check did not report dev for every disk")

        append = (f"cow_spacesize=1G archisobasedir=arch archisosearchuuid={ISO_UUID} "
                  "console=ttyS0,115200 quiet loglevel=3 panic=3 "
                  'systemd.run="/usr/bin/mount -o ro /dev/vda /mnt" '
                  'systemd.run="/usr/bin/python3 -B -E -s /mnt/supervisor.py" '
                  "systemd.run_success_action=poweroff systemd.run_failure_action=poweroff")
        qemu_args = [
            QEMU, "-name", name, "-S", "-display", "none", "-monitor", "stdio", "-no-reboot", "-nic", "none",
            "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "3584",
            "-serial", f"file:{vm / 'console.log'}", "-serial", f"file:{vm / 'channel.log'}",
            "-pidfile", str(vm / "qemu.pid"),
            "-kernel", str(kernel), "-initrd", str(initrd), "-append", append,
            "-drive", f"media=cdrom,if=ide,format=raw,readonly=on,file={iso}",
            "-drive", f"if=virtio,format=raw,readonly=on,file={vm / 'seed.iso'}",
            "-drive", f"if=virtio,format=raw,file={vm / 'job.img'}",
        ]
        runtime = profile["budgets"]["job_wall_seconds"] + SETUP_MARGIN
        scope_args = ["systemd-run", "--user", "--quiet", "--collect", "--scope", f"--unit={scope}",
                      "--slice=t3build.slice", "-p", "CPUQuota=200%", "-p", "TasksMax=512",
                      "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0", "-p", f"RuntimeMaxSec={runtime}",
                      "-p", "TimeoutStopSec=5s", "-p", "OOMPolicy=kill"]
        proc = subprocess.Popen(scope_args + qemu_args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        launched = time.monotonic()
        monitor = Monitor(proc)
        banner = monitor.read_until(rb"\(qemu\) ", 20)
        pidfile = vm / "qemu.pid"
        pid = int(pidfile.read_text().strip()) if pidfile.exists() and pidfile.read_text().strip() else None
        if banner is None or pid is None:
            raise RuntimeError("QEMU monitor or pidfile missing")
        record["qemu"] = {"pid_known": True, "monitor_seconds": round(time.monotonic() - launched, 3)}

        exe = os.readlink(f"/proc/{pid}/exe")
        argv = [a.decode() for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]
        checks["qemu_binary"] = {"exe_is_qemu": exe == QEMU, "pass": exe == QEMU}
        problems = check_cmdline(argv, vm, iso)
        checks["qemu_devices"] = {"problems": problems, "pass": not problems}
        line = next(l for l in Path(f"/proc/{pid}/cgroup").read_text().splitlines() if l.startswith("0::"))
        group = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
        values = {k: (group / k).read_text().strip() for k in ("cpu.max", "memory.max", "memory.swap.max", "pids.max")}
        in_slice = group.parent == SLICE_DIR and group.name == scope
        checks["host_cgroup"] = {"values": values, "in_t3build_slice": in_slice,
                                 "pass": in_slice and values == expect}
        source = storage_facts(vm)
        majmin = parent_disk_majmin(source) if source.startswith("/dev/") else None
        io_lines = (SLICE_DIR / "io.max").read_text().split("\n")
        io_line = next((l for l in io_lines if majmin and l.startswith(majmin + " ")), "")
        checks["host_parent_io"] = {"device": majmin, "line": io_line,
                                    "pass": bool(re.search(r"[rw]bps=[0-9]+", io_line))}
        writable = [vm / "job.img", vm / "console.log", vm / "channel.log", pidfile]
        locations = {p.name: {"regular": p.is_file() and not p.is_symlink(), "parent_is_vm": p.parent == vm,
                              "source": storage_facts(p)} for p in writable}
        checks["vm_state_location"] = {"files": locations, "source": source,
                                       "pass": source == EXPECTED_SOURCE and all(
                                           f["regular"] and f["parent_is_vm"] and f["source"] == EXPECTED_SOURCE
                                           for f in locations.values())}
        status = monitor.command("info status")
        paused = status is not None and "VM status: paused (prelaunch)" in status
        checks["qemu_paused"] = {"answer": (status or "").replace("(qemu)", "").strip()[-120:], "pass": paused}
        checks["serial_before_permit"] = {"console": (vm / "console.log").stat().st_size,
                                          "channel": (vm / "channel.log").stat().st_size}
        gate = ("vm_check", "qemu_binary", "qemu_devices", "host_cgroup", "host_parent_io", "vm_state_location",
                "qemu_paused")
        if all(checks[c]["pass"] for c in gate) and checks["serial_before_permit"] == {"console": 0, "channel": 0}:
            record["permit"]["verified"] = True
            record["permit"]["seconds_after_launch"] = round(time.monotonic() - launched, 3)
            monitor.command("cont")
            record["permit"]["cont_sent"] = True
        else:
            record["permit"]["refused"] = [c for c in gate if not checks[c]["pass"]]
            raise RuntimeError("permit refused: " + ", ".join(record["permit"]["refused"] or ["serial bytes"]))

        drain = threading.Thread(target=monitor.drain, args=(stop_drain,), daemon=True)
        drain.start()
        try:
            proc.wait(timeout=runtime)
            record["timed_out"] = False
        except subprocess.TimeoutExpired:
            record["timed_out"] = True
            failures.append("guest exceeded its runtime")
        record["qemu_exit"] = proc.returncode
        record["guest_wall_seconds"] = round(time.monotonic() - launched, 3)
    except Exception as error:  # Teardown below runs for every failure.
        failures.append(f"{type(error).__name__}: {error}"[:500])
    finally:
        stop_drain.set()
        teardown = {}
        if proc is not None and proc.poll() is None:
            try:
                proc.stdin.write(b"quit\n")
                proc.stdin.flush()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                run(["systemctl", "--user", "stop", scope], check=False, timeout=30)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
        if proc is not None:
            teardown["launcher_stderr_tail"] = proc.stderr.read().decode(errors="replace")[-1000:]
        if vm.exists():
            for serial, target in (("console.log", "console.log"), ("channel.log", "channel.bin")):
                path = vm / serial
                if path.exists():
                    data = path.read_bytes()
                    record[f"{serial.split('.')[0]}_serial"] = {"bytes": len(data),
                                                                 "sha256": hashlib.sha256(data).hexdigest()}
                    (evidence / target).write_bytes(data[:SERIAL_COPY_BYTES])
        (evidence / "run.key").write_text(key.hex() + "\n")
        os.chmod(evidence / "run.key", 0o600)
        if defined:
            run(["virsh", "-c", "qemu:///session", "undefine", name], check=False)
        listed = run(["virsh", "-c", "qemu:///session", "list", "--all", "--name"], check=False).stdout.split()
        shutil.rmtree(vm, ignore_errors=True)
        shutil.rmtree(scratch, ignore_errors=True)
        qemu_left = run(["pgrep", "-f", f"^{QEMU} -name {name}"], check=False).stdout.strip()
        state = run(["systemctl", "--user", "is-active", scope], check=False).stdout.strip()
        teardown.update(qemu_absent=not qemu_left, scope_absent=state in ("inactive", "unknown", "failed", ""),
                        domain_absent=name not in listed, vm_dir_absent=not vm.exists(),
                        scratch_absent=not scratch.exists())
        record["teardown"] = teardown
        if not all(teardown[k] for k in ("qemu_absent", "scope_absent", "domain_absent", "vm_dir_absent",
                                         "scratch_absent")):
            failures.append("teardown incomplete")
        record["total_seconds"] = round(time.monotonic() - started, 3)
        (evidence / "host-record.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    print(json.dumps({"case": options.case, "label": options.label, "failures": failures,
                      "permit": record["permit"], "qemu_exit": record.get("qemu_exit"),
                      "wall": record.get("guest_wall_seconds"), "total": record.get("total_seconds")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
