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

Contract: one VM at a time, a bounded systemd scope with the plan limits, a
verified cgroup before the guest gets any time to run workflow code, a
bounded wait, and a teardown that is verified even after failures. The
script exits non-zero when any host check or the teardown fails.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import time

ISO = Path("/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions/archlinux-2026.12.01-x86_64.iso")
ISO_SHA256 = "f8afaefe7db7f33017f6b510526f565867b4482977c68e8b2d3b6471f274f468"
ISO_UUID = "2026-12-01-16-10-24-00"
VM_ROOT = Path("/mnt/SSD_NVME_4TB/Development/VMs")
QEMU = "/usr/bin/qemu-system-x86_64"
SLICE_DIR = Path("/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/t3build.slice")
EXPECTED_CGROUP = {
    "cpu.max": "200000 100000",
    "memory.max": "4294967296",
    "memory.swap.max": "0",
    "pids.max": "512",
}
OUT_BYTES = 256 * 1024 * 1024
DIAG_BYTES = 256 * 1024 * 1024
REPORT_PREFIX = b"GP-M0-GUEST-REPORT"


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def run(args, timeout=60, check=True):
    return subprocess.run(args, check=check, text=True, capture_output=True, timeout=timeout)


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


def read_cgroup(pid):
    line = next(l for l in Path(f"/proc/{pid}/cgroup").read_text().splitlines() if l.startswith("0::"))
    group = Path("/sys/fs/cgroup") / line[3:].lstrip("/")
    values = {key: (group / key).read_text().strip() for key in EXPECTED_CGROUP}
    return str(group), values


def safe_extract(image, target):
    """Extract an untrusted tar from a raw disk; refuse links and escapes."""
    members = []
    try:
        with tarfile.open(image, "r:") as archive:
            for member in archive.getmembers():
                if not (member.isfile() or member.isdir()):
                    members.append({"name": member.name, "refused": "not a regular file or directory"})
                    continue
                archive.extract(member, target, filter="data")
                if member.isfile():
                    members.append({"name": member.name, "size": member.size,
                                    "sha256": sha256_file(target / member.name)})
    except tarfile.ReadError as error:
        return {"error": f"no readable tar: {error}"}
    return {"members": members}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--seed", type=Path, required=True)
    parser.add_argument("--evidence", type=Path, required=True)
    parser.add_argument("--runtime", type=int, default=300)
    parser.add_argument("--label", default="guest")
    options = parser.parse_args()
    if not os.environ.get("TMPDIR", "").startswith("/mnt/SSD_NVME_4TB/Development/"):
        sys.exit("refusing to run outside t3-build")
    if options.runtime > 1800:
        sys.exit("runtime above the 1800 s job budget")
    if run(["pgrep", "-f", "^" + QEMU + " -name gp-m0-"], check=False).stdout.strip():
        sys.exit("another M0 guest is running; M0 runs one VM at a time")
    # Emulators owned by other sessions keep running under their own units;
    # the record lists them so resource measurements can be read in context.
    others = run(["pgrep", "-a", "-f", "^" + QEMU], check=False).stdout.split("\n")

    name = f"gp-m0-{options.label}-{secrets.token_hex(4)}"
    vm = VM_ROOT / name
    evidence = options.evidence
    evidence.mkdir(parents=True, exist_ok=False)
    record = {"name": name, "label": options.label, "host": {}, "guest_telemetry": {},
              "classification": {
                  "host": "independent: QEMU process, cgroup, exit status, timing, byte positions and hashes of host-owned files",
                  "guest_telemetry": "written by the guest after boot; not independent evidence of any step"}}
    host = record["host"]
    host["other_emulators_at_start"] = [line.split(" -name ")[1].split()[0] for line in others if " -name " in line]
    failures = []
    proc = None
    scope = f"{name}.scope"
    defined = False
    started = time.monotonic()
    try:
        if sha256_file(ISO) != ISO_SHA256:
            raise RuntimeError("ISO digest mismatch")
        host["iso_sha256"] = ISO_SHA256
        vm.mkdir(parents=True)
        kernel, initrd = vm / "vmlinuz-linux", vm / "initramfs-linux.img"
        for member, target in (("arch/boot/x86_64/vmlinuz-linux", kernel),
                               ("arch/boot/x86_64/initramfs-linux.img", initrd)):
            with open(target, "wb") as handle:
                subprocess.run(["bsdtar", "-xOf", str(ISO), member], stdout=handle, check=True, timeout=120)
        run(["xorriso", "-as", "mkisofs", "-r", "-J", "-quiet", "-o", str(vm / "seed.iso"), str(options.seed)], timeout=300)
        host["seed_iso_sha256"] = sha256_file(vm / "seed.iso")
        for image, size in (("out.img", OUT_BYTES), ("diag.img", DIAG_BYTES)):
            with open(vm / image, "wb") as handle:
                handle.truncate(size)
        append = (f"cow_spacesize=1G archisobasedir=arch archisosearchuuid={ISO_UUID} "
                  "console=ttyS0,115200 panic=3 "
                  'systemd.run="/usr/bin/mount -o ro /dev/vda /mnt" '
                  'systemd.run="/bin/bash /mnt/check" '
                  "systemd.run_success_action=poweroff systemd.run_failure_action=poweroff")
        xml = vm / "domain.xml"
        xml.write_text(domain_xml(name, vm, kernel, initrd, append))
        run(["virsh", "-c", "qemu:///session", "define", "--validate", str(xml)])
        defined = True
        check = run(["t3-vm-check", "--connect", "qemu:///session", name], check=False)
        host["t3_vm_check"] = {"exit": check.returncode, "output": check.stdout.strip().splitlines()}
        if check.returncode != 0 or " OFF" in check.stdout:
            raise RuntimeError("t3-vm-check rejected the domain paths")
        foreign = [str(p) for p in vm.rglob("*") if not str(p).startswith(str(vm) + "/")]
        if foreign:
            raise RuntimeError(f"paths outside the VM directory: {foreign}")

        qemu_args = [
            QEMU, "-name", name, "-display", "none", "-monitor", "none", "-no-reboot", "-nic", "none",
            "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", "2", "-m", "3584",
            "-serial", f"file:{vm / 'serial.log'}", "-pidfile", str(vm / "qemu.pid"),
            "-kernel", str(kernel), "-initrd", str(initrd), "-append", append,
            "-drive", f"media=cdrom,if=ide,format=raw,readonly=on,file={ISO}",
            "-drive", f"if=virtio,format=raw,readonly=on,file={vm / 'seed.iso'}",
            "-drive", f"if=virtio,format=raw,file={vm / 'out.img'}",
            "-drive", f"if=virtio,format=raw,file={vm / 'diag.img'}",
        ]
        runtime = options.runtime + 30
        scope_args = ["systemd-run", "--user", "--quiet", "--collect", "--scope", f"--unit={scope}",
                      "--slice=t3build.slice", "-p", "CPUQuota=200%", "-p", "TasksMax=512",
                      "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0", "-p", f"RuntimeMaxSec={runtime}",
                      "-p", "TimeoutStopSec=3s", "-p", "OOMPolicy=kill"]
        # No monitor socket exists to start QEMU paused, so the cgroup is read
        # right after the pidfile appears; the record keeps both delays so the
        # gap to guest userspace (seconds of kernel boot) stays visible.
        host["qemu_argv"] = qemu_args
        proc = subprocess.Popen(scope_args + qemu_args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        launched = time.monotonic()
        pid = None
        while time.monotonic() - launched < 20:
            pidfile = vm / "qemu.pid"
            if pidfile.exists() and pidfile.read_text().strip():
                pid = int(pidfile.read_text().strip())
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)
        if pid is None:
            raise RuntimeError("QEMU did not write its pidfile")
        exe = os.readlink(f"/proc/{pid}/exe")
        group, values = read_cgroup(pid)
        host["qemu"] = {"pid": pid, "exe": exe, "cgroup": group, "limits": values,
                        "pidfile_seconds_after_launch": round(time.monotonic() - launched, 3),
                        "cmdline": [a.decode() for a in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") if a]}
        host["slice"] = {key: (SLICE_DIR / key).read_text().strip() for key in ("io.max", "memory.max")}
        if exe != QEMU:
            failures.append(f"qemu exe {exe}")
        if values != EXPECTED_CGROUP:
            failures.append(f"cgroup limits {values}")
        if not group.startswith(str(SLICE_DIR) + "/") or not group.endswith("/" + scope):
            failures.append(f"cgroup path {group}")
        if failures:
            raise RuntimeError("host enforcement missing: " + "; ".join(failures))
        host["enforcement_verified_seconds_after_launch"] = round(time.monotonic() - launched, 3)

        try:
            proc.wait(timeout=runtime + 5)
            host["timed_out"] = False
        except subprocess.TimeoutExpired:
            host["timed_out"] = True
            failures.append("guest exceeded its runtime")
        host["qemu_exit"] = proc.returncode
        host["wall_seconds"] = round(time.monotonic() - launched, 3)
    except Exception as error:  # Teardown below must run for every failure.
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        teardown = {}
        if proc is not None and proc.poll() is None:
            run(["systemctl", "--user", "stop", scope], check=False, timeout=30)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.send_signal(signal.SIGKILL)
                proc.wait(timeout=10)
        if proc is not None:
            teardown["launcher_stderr"] = proc.stderr.read().decode(errors="replace")[-2000:]
        if vm.exists():
            serial = vm / "serial.log"
            if serial.exists():
                data = serial.read_bytes()
                (evidence / "serial.log").write_bytes(data[:4 * 1024 * 1024])
                offsets = []
                start = 0
                while (index := data.find(REPORT_PREFIX, start)) != -1:
                    end = data.find(b"\n", index)
                    offsets.append({"offset": index, "line": data[index:end if end != -1 else None].decode(errors="replace").strip()})
                    start = index + 1
                host["serial"] = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                  "report_lines": offsets}
            for image, label in (("out.img", "export"), ("diag.img", "diagnostics")):
                if (vm / image).exists():
                    host[f"{label}_disk_sha256"] = sha256_file(vm / image)
                    target = evidence / label
                    target.mkdir()
                    record["guest_telemetry"][label] = safe_extract(vm / image, target)
        if defined:
            run(["virsh", "-c", "qemu:///session", "undefine", name], check=False)
        listed = run(["virsh", "-c", "qemu:///session", "list", "--all", "--name"], check=False).stdout.split()
        shutil.rmtree(vm, ignore_errors=True)
        pid = host.get("qemu", {}).get("pid")
        teardown["qemu_absent"] = pid is None or not Path(f"/proc/{pid}").exists()
        teardown["scope_absent"] = run(["systemctl", "--user", "is-active", scope], check=False).stdout.strip() in ("inactive", "unknown", "failed", "")
        teardown["domain_absent"] = name not in listed
        teardown["vm_dir_absent"] = not vm.exists()
        host["teardown"] = teardown
        if not all(teardown[k] for k in ("qemu_absent", "scope_absent", "domain_absent", "vm_dir_absent")):
            failures.append("teardown incomplete")
        host["total_seconds"] = round(time.monotonic() - started, 3)
        record["failures"] = failures
        (evidence / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    print(json.dumps({"name": name, "failures": failures, "qemu_exit": host.get("qemu_exit"),
                      "wall": host.get("wall_seconds"), "reports": host.get("serial", {}).get("report_lines")}))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
