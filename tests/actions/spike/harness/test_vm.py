"""Offline checks for vm.py's launch, enforcement, collection and teardown rules.

Every service (pgrep, systemctl, virsh, systemd-run, QEMU) is a stub; no
VM, guest or host service is touched. Paths are synthetic trees in a
temporary directory.

Run from the repository root:
    python3 -IB -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import contextlib
import hashlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import case_args  # noqa: E402
import vm  # noqa: E402


def done(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


class FakeServices:
    """Stand-in for vm.run: answers by command name and records every call."""

    def __init__(self, pgrep=done(1), show=done(0, "LoadState=not-found\nActiveState=inactive\n"),
                 listing=done(0, "\n"), undefine=done(0), stop=done(0)):
        self.answers = {"pgrep": pgrep, "show": show, "list": listing, "undefine": undefine, "stop": stop}
        self.calls = []

    def __call__(self, args, timeout=60, check=True):
        assert timeout and timeout <= 300, args
        self.calls.append(list(args))
        if args[0] == "pgrep":
            key = "pgrep"
        elif args[0] == "systemctl":
            key = args[2]
        elif args[0] == "virsh":
            key = args[3]
        else:
            raise AssertionError(f"unexpected command {args}")
        answer = self.answers[key]
        if isinstance(answer, BaseException):
            raise answer
        if check and answer.returncode:
            raise subprocess.CalledProcessError(answer.returncode, args, answer.stdout, answer.stderr)
        return answer

    def ran(self, word):
        return [c for c in self.calls if word in c]


class FakeProc:
    def __init__(self, pid=4242, running=False, wait_times_out=False):
        self.pid = pid
        self.running = running
        self.wait_times_out = wait_times_out
        self.returncode = None if running else 0
        self.signals = []

    def poll(self):
        return None if self.running else self.returncode

    def wait(self, timeout=None):
        assert timeout is not None
        if self.wait_times_out:
            raise subprocess.TimeoutExpired("qemu", timeout)
        self.running = False
        self.returncode = -9
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        self.wait_times_out = False


def tar_bytes(entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(os.path.realpath(self.tmp.name))
        self.addCleanup(self.tmp.cleanup)
        self.proc_root = self.root / "proc"
        self.cgroup_root = self.root / "cgroup"
        self.proc_root.mkdir()
        self.cgroup_root.mkdir()
        for name, value in (("PROC", self.proc_root), ("CGROUP_ROOT", self.cgroup_root),
                            ("VM_ROOT", self.root / "VMs")):
            patcher = mock.patch.object(vm, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        (self.root / "VMs").mkdir()


class AlignedBounds(unittest.TestCase):
    def test_label_and_runtime_bounds_match_case_args(self):
        self.assertEqual(vm.LABEL.pattern, case_args.NAME.pattern)
        self.assertEqual(case_args.INTEGER_BOUNDS["runtime"], (1, vm.MAX_RUNTIME))
        self.assertLessEqual(case_args.INTEGER_BOUNDS["deadline"][1], vm.MAX_RUNTIME)
        self.assertEqual(vm.MAX_RUNTIME + vm.BOOT_ALLOWANCE + vm.WAIT_GRACE, 1800)

    def test_runtime_including_allowances_stays_within_budget(self):
        for runtime in (0, -1, vm.MAX_RUNTIME + 1, 1800):
            with self.subTest(runtime=runtime):
                self.assertIsNotNone(vm.validate_options(runtime, "ok"))
        for runtime in (1, 300, vm.MAX_RUNTIME):
            with self.subTest(runtime=runtime):
                self.assertIsNone(vm.validate_options(runtime, "ok"))

    def test_label_cannot_leave_the_vm_root(self):
        for label in ("../x", "a/b", "", ".hidden", "..", "x" * 65, "a b", "a\nb"):
            with self.subTest(label=label):
                self.assertIsNotNone(vm.validate_options(300, label))
        self.assertIsNone(vm.validate_options(300, "runner-po.exit_74"))


class LaunchPaths(Scratch):
    def build(self):
        name = "gp-m0-case-0123abcd"
        path = vm.create_owned_dir(vm.VM_ROOT, name)
        kernel, initrd = path / "vmlinuz-linux", path / "initramfs-linux.img"
        for file in (kernel, initrd, path / "seed.iso", path / "out.img", path / "diag.img"):
            with vm.create_file(file):
                pass
        return path, vm.qemu_command(name, path, kernel, initrd, "console=ttyS0")

    def test_actual_qemu_argv_passes_when_every_path_is_owned(self):
        path, argv = self.build()
        roles = [flag for flag, _ in vm.launch_paths(argv)]
        self.assertEqual(roles.count("-drive"), 4)
        self.assertIn("-serial", roles)
        self.assertEqual(vm.check_launch_paths(path, argv), [])
        self.assertEqual(vm.check_vm_tree(path), [])

    def test_symlinked_disk_and_planted_serial_link_are_refused(self):
        path, argv = self.build()
        outside = self.root / "outside.img"
        outside.write_bytes(b"x")
        (path / "out.img").unlink()
        (path / "out.img").symlink_to(outside)
        (path / "serial.log").symlink_to(outside)
        problems = vm.check_launch_paths(path, argv)
        self.assertTrue(any("out.img is not a regular file" in p for p in problems), problems)
        self.assertTrue(any("serial.log already exists" in p for p in problems), problems)
        self.assertEqual(len(vm.check_vm_tree(path)), 2)

    def test_path_outside_the_vm_directory_is_refused(self):
        path, argv = self.build()
        argv = [a.replace(f"{path}/diag.img", f"{path}/../diag.img") for a in argv]
        argv = [a.replace(f"{path}/vmlinuz-linux", str(self.root / "vmlinuz-linux")) for a in argv]
        problems = vm.check_launch_paths(path, argv)
        self.assertEqual(len(problems), 2, problems)

    def test_owned_dir_refuses_symlinked_root_and_existing_entry(self):
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real)
        with self.assertRaises(RuntimeError):
            vm.create_owned_dir(link, "gp-m0-a-1")
        vm.create_owned_dir(real, "gp-m0-a-1")
        with self.assertRaises(FileExistsError):
            vm.create_owned_dir(real, "gp-m0-a-1")
        with self.assertRaises(RuntimeError):
            vm.create_owned_dir(real, "../escape")
        with self.assertRaises(FileExistsError):
            target = real / "planted"
            os.symlink(self.root / "elsewhere", target)
            vm.create_file(target)
        self.assertFalse((self.root / "elsewhere").exists())


class Enforcement(Scratch):
    UID = 4321

    def process(self, pid=77, exe=vm.QEMU, scope="gp-m0-a-1.scope", limits=None, io_max="259:0 rbps=1000 wbps=max"):
        slice_dir = vm.slice_dir(self.UID)
        group = slice_dir / scope
        group.mkdir(parents=True)
        for key, value in (limits or vm.EXPECTED_CGROUP).items():
            (group / key).write_text(value + "\n")
        if io_max is not None:
            (slice_dir / "io.max").write_text(io_max + "\n")
        (slice_dir / "memory.max").write_text("8589934592\n")
        proc = self.proc_root / str(pid)
        proc.mkdir()
        (proc / "exe").symlink_to(exe)
        rel = str(group.relative_to(self.cgroup_root))
        (proc / "cgroup").write_text(f"0::/{rel}\n")
        (proc / "cmdline").write_bytes(b"\0".join([vm.QEMU.encode(), b"-name", b"gp-m0-a-1"]) + b"\0")
        return pid

    def check(self, pid, scope="gp-m0-a-1.scope", device="259:0"):
        with mock.patch.object(vm, "storage_device", return_value=device):
            return vm.check_enforcement(pid, scope, self.root, uid=self.UID)

    def test_complete_enforcement_has_no_problems(self):
        observed, problems = self.check(self.process())
        self.assertEqual(problems, [])
        self.assertEqual(observed["limits"], vm.EXPECTED_CGROUP)
        self.assertEqual(observed["slice"]["vm_disk_device"], "259:0")

    def test_missing_or_unlimited_io_is_a_failure(self):
        for io_max in (None, "259:0 rbps=max wbps=max riops=max wiops=max", "8:0 rbps=1 wbps=1"):
            with self.subTest(io_max=io_max):
                self.setUp()
                _, problems = self.check(self.process(io_max=io_max))
                self.assertTrue(any("io" in p.lower() for p in problems), problems)

    def test_wrong_limits_exe_or_scope_are_failures(self):
        swap = dict(vm.EXPECTED_CGROUP, **{"memory.swap.max": "max"})
        _, problems = self.check(self.process(limits=swap))
        self.assertTrue(any("cgroup limits" in p for p in problems), problems)
        self.setUp()
        _, problems = self.check(self.process(exe="/usr/bin/other"), scope="gp-m0-other.scope")
        self.assertTrue(any("exe" in p for p in problems) and any("cgroup path" in p for p in problems), problems)

    def test_unidentified_storage_device_fails_closed(self):
        pid = self.process()
        with mock.patch.object(vm, "storage_device", side_effect=RuntimeError("no mount")):
            _, problems = vm.check_enforcement(pid, "gp-m0-a-1.scope", self.root, uid=self.UID)
        self.assertTrue(any("I/O enforcement" in p for p in problems), problems)

    def test_storage_device_maps_partition_and_btrfs_source_to_whole_disk(self):
        sysblock = self.root / "sys/dev/block"
        disk = self.root / "sys/devices/nvme0n1"
        (disk / "nvme0n1p2").mkdir(parents=True)
        (disk / "dev").write_text("259:0\n")
        (disk / "nvme0n1p2/partition").write_text("2\n")
        sysblock.mkdir(parents=True)
        (sysblock / "259:2").symlink_to(disk / "nvme0n1p2")
        data = self.root / "data dir"
        data.mkdir()
        mountinfo = self.root / "mountinfo"
        mountinfo.write_text(
            "1 0 8:1 / / rw - ext4 /dev/sda1 rw\n"
            f"2 1 0:56 / {str(data).replace(' ', chr(92) + '040')} rw shared:1 - btrfs /dev/nvme0n1p2 rw\n")
        with mock.patch.object(vm, "SYS_BLOCK", sysblock), mock.patch.object(vm, "MOUNTINFO", mountinfo), \
                mock.patch.object(vm, "block_rdev", return_value=(259, 2)):
            self.assertEqual(vm.storage_device(data / "VMs"), "259:0")
        with mock.patch.object(vm, "SYS_BLOCK", sysblock), mock.patch.object(vm, "MOUNTINFO", mountinfo), \
                mock.patch.object(vm, "block_rdev", return_value=None):
            with self.assertRaises(RuntimeError):
                vm.storage_device(data / "VMs")
        with mock.patch.object(vm, "SYS_BLOCK", sysblock), mock.patch.object(vm, "MOUNTINFO", mountinfo):
            with self.assertRaises(RuntimeError):
                vm.storage_device(self.root)


class SerialBounds(Scratch):
    def test_retains_four_mib_hashes_all_and_finds_late_report(self):
        filler = b"boot noise\n" * ((vm.SERIAL_KEEP // 11) + 1000)
        data = filler + b"GP-M0-GUEST-REPORT exit=0\n"
        serial = self.root / "serial.log"
        serial.write_bytes(data)
        summary, problem = vm.collect_serial(serial, self.root / "kept.log")
        self.assertIsNone(problem)
        self.assertEqual((self.root / "kept.log").stat().st_size, vm.SERIAL_KEEP)
        self.assertEqual(summary["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(summary["bytes"], len(data))
        self.assertEqual(summary["report_lines"], [{"offset": len(filler), "line": "GP-M0-GUEST-REPORT exit=0"}])

    def test_oversized_log_is_marked_incomplete(self):
        serial = self.root / "serial.log"
        serial.write_bytes(b"x" * 5000)
        with mock.patch.object(vm, "SERIAL_HASH_LIMIT", 4096):
            summary, problem = vm.collect_serial(serial, self.root / "kept.log")
        self.assertIn("exceeds", problem)
        self.assertFalse(summary["hash_complete"])
        self.assertNotIn("sha256", summary)
        self.assertEqual(summary["sha256_prefix"], hashlib.sha256(b"x" * 4096).hexdigest())

    def test_report_scan_is_bounded_and_handles_split_prefix(self):
        scanner = vm.ReportScanner()
        scanner.feed(b"abc GP-M0-GUE")
        scanner.feed(b"ST-REPORT exit=3\nGP-M0-GUEST-REPORT " + b"y" * 2000)
        scanner.feed(b"", final=True)
        self.assertEqual(scanner.lines[0], {"offset": 4, "line": "GP-M0-GUEST-REPORT exit=3"})
        self.assertEqual(len(scanner.lines[1]["line"]), vm.REPORT_LINE_BYTES)
        self.assertLessEqual(len(scanner.buf), vm.REPORT_LINE_BYTES)
        with mock.patch.object(vm, "REPORT_LINES_MAX", 2):
            many = vm.ReportScanner()
            many.feed(b"GP-M0-GUEST-REPORT a\n" * 5, final=True)
        self.assertEqual(len(many.lines), 2)
        self.assertTrue(many.truncated)

    def test_symlinked_serial_is_not_followed(self):
        target = self.root / "secret"
        target.write_bytes(b"GP-M0-GUEST-REPORT exit=0\n")
        (self.root / "serial.log").symlink_to(target)
        with self.assertRaises(OSError):
            vm.collect_serial(self.root / "serial.log", self.root / "kept.log")


class ArchiveBounds(Scratch):
    def extract(self, entries, **limits):
        image = self.root / "out.img"
        image.write_bytes(tar_bytes(entries))
        target = self.root / "x"
        target.mkdir(exist_ok=True)
        with mock.patch.multiple(vm, **limits) if limits else contextlib.nullcontext():
            return vm.safe_extract(image, target)

    def test_member_count_limit(self):
        with self.assertRaises(vm.ArchiveRefused) as caught:
            self.extract([(f"evidence/{i}", b"a") for i in range(3)], TAR_MEMBERS_MAX=2)
        self.assertEqual(len(caught.exception.members), 2)

    def test_per_member_and_total_byte_limits(self):
        with self.assertRaises(vm.ArchiveRefused):
            self.extract([("evidence/big", b"x" * 11)], TAR_MEMBER_BYTES=10)
        with self.assertRaises(vm.ArchiveRefused) as caught:
            self.extract([("evidence/a", b"x" * 6), ("evidence/b", b"x" * 6)], TAR_TOTAL_BYTES=10)
        self.assertEqual([m["name"] for m in caught.exception.members], ["evidence/a"])
        self.assertFalse((self.root / "x/evidence/b").exists())

    def test_name_length_and_depth_limits(self):
        with self.assertRaises(vm.ArchiveRefused):
            self.extract([("e/" + "n" * 300, b"x")])
        with self.assertRaises(vm.ArchiveRefused):
            self.extract([("/".join(["d"] * 40), b"x")])

    def test_within_bounds_matches_previous_result(self):
        got = self.extract([("evidence/a", b"one")])
        self.assertEqual(got, {"members": [{"name": "evidence/a", "size": 3,
                                            "sha256": hashlib.sha256(b"one").hexdigest()}]})


class Teardown(Scratch):
    def context(self, proc=None, pid=4242, defined=True, with_files=True):
        name = "gp-m0-case-0123abcd"
        path = vm.VM_ROOT / name
        evidence = self.root / "ev"
        evidence.mkdir()
        record = {"name": name, "host": {}, "guest_telemetry": {}}
        if pid is not None:
            record["host"]["qemu"] = {"pid": pid, "cgroup": str(self.cgroup_root / "gone.scope")}
        ctx = {"name": name, "scope": f"{name}.scope", "vm": path, "evidence": evidence, "record": record,
               "failures": [], "proc": proc, "started": 0.0, "defined": defined}
        if with_files:
            path.mkdir()
            ctx["vm_created"] = True
            (path / "serial.log").write_bytes(b"GP-M0-GUEST-REPORT exit=0\n")
            (path / "out.img").write_bytes(tar_bytes([("evidence/a", b"one")]))
            (path / "diag.img").write_bytes(tar_bytes([("../escape", b"x")]))
            ctx["launcher_log"] = path / "launcher.log"
            ctx["launcher_log"].write_bytes(b"L" * 5000)
        return ctx

    def finish(self, ctx, services):
        with mock.patch.object(vm, "run", services):
            vm.finish(ctx, vm.Steps())
        record = json.loads((ctx["evidence"] / "record.json").read_text())
        return record

    def test_collection_errors_do_not_skip_cleanup_or_record(self):
        ctx = self.context()
        services = FakeServices()
        with mock.patch.object(vm, "collect_serial", side_effect=MemoryError("serial")):
            record = self.finish(ctx, services)
        self.assertIn("collect_serial", record["step_errors"])
        self.assertIn("extract_diagnostics", record["step_errors"])
        self.assertIn("outside the destination", record["guest_telemetry"]["diagnostics"]["error"])
        self.assertTrue(record["guest_telemetry"]["diagnostics"]["incomplete"])
        self.assertEqual(record["guest_telemetry"]["export"]["members"][0]["name"], "evidence/a")
        self.assertTrue(services.ran("undefine"))
        self.assertTrue(record["host"]["teardown"]["vm_dir_absent"])
        self.assertFalse(record["complete"])
        self.assertIn("collect_serial", record["incomplete"])
        self.assertTrue(any(f.startswith("collect_serial") for f in record["failures"]))
        self.assertEqual(len(record["host"]["teardown"]["launcher_output"]["tail"]), vm.LAUNCHER_TAIL)
        self.assertFalse((ctx["evidence"] / "escape").exists())

    def test_clean_run_is_complete(self):
        ctx = self.context()
        (ctx["vm"] / "diag.img").write_bytes(tar_bytes([("diag/x", b"1")]))
        record = self.finish(ctx, FakeServices())
        self.assertTrue(record["complete"], record)
        self.assertEqual(record["failures"], [])
        self.assertEqual(record["host"]["serial"]["report_lines"][0]["line"], "GP-M0-GUEST-REPORT exit=0")

    def test_unreadable_disk_is_an_incomplete_collection(self):
        for filename, channel in (("out.img", "export"), ("diag.img", "diagnostics")):
            with self.subTest(channel=channel):
                ctx = self.context_again()
                (ctx["vm"] / "diag.img").write_bytes(tar_bytes([]))
                (ctx["vm"] / filename).write_bytes(b"truncated")
                record = self.finish(ctx, FakeServices())
                self.assertIn("error", record["guest_telemetry"][channel])
                self.assertFalse(record["complete"])
                self.assertIn(f"extract_{channel}", record["incomplete"])
                self.assertTrue(record["failures"])
                self.assertTrue(record["host"]["teardown"]["vm_dir_absent"])

    def test_inconclusive_queries_fail_closed_and_keep_state(self):
        cases = {
            "pgrep error": (dict(pgrep=done(2, "", "")), "qemu_absent"),
            "empty scope answer": (dict(show=done(0, "", "")), "scope_absent"),
            "scope query failed": (dict(show=done(1, "", "Failed to connect to bus")), "scope_absent"),
            "scope still active": (dict(show=done(0, "LoadState=loaded\nActiveState=active\n")), "scope_absent"),
            "scope still loaded": (dict(show=done(0, "LoadState=loaded\nActiveState=inactive\n")), "scope_absent"),
            "scope failed": (dict(show=done(0, "LoadState=loaded\nActiveState=failed\n")), "scope_absent"),
            "domain unknown": (dict(listing=done(1)), "domain_absent"),
            "domain still defined": (dict(listing=done(0, "gp-m0-case-0123abcd\n")), "domain_absent"),
            "pgrep timeout": (dict(pgrep=subprocess.TimeoutExpired("pgrep", 10)), "qemu_absent"),
        }
        for label, (answers, check) in cases.items():
            with self.subTest(label):
                self.setUp()
                ctx = self.context()
                record = self.finish(ctx, FakeServices(**answers))
                self.assertFalse(record["host"]["teardown"][check])
                self.assertIn("vm_dir_retained", record["host"]["teardown"])
                self.assertTrue(ctx["vm"].exists())
                self.assertIn(check, record["incomplete"])
                self.assertTrue(any("teardown incomplete" in f for f in record["failures"]))

    def test_failed_domain_listing_is_not_absence(self):
        ctx = self.context()
        record = self.finish(ctx, FakeServices(listing=done(1, "", "error: failed to connect")))
        self.assertFalse(record["host"]["teardown"]["domain_absent"])
        self.assertIn("domain_absent", record["step_errors"])
        record_failed_undefine = self.finish(self.context_again(), FakeServices(undefine=done(1, "", "busy")))
        self.assertIn("undefine", record_failed_undefine["step_errors"])

    def context_again(self):
        self.setUp()
        return self.context()

    def test_live_or_unknown_process_blocks_deletion(self):
        ctx = self.context(pid=4242)
        (self.proc_root / "4242").mkdir()
        record = self.finish(ctx, FakeServices())
        self.assertFalse(record["host"]["teardown"]["qemu_absent"])
        self.assertTrue(ctx["vm"].exists())

        self.setUp()
        ctx = self.context(pid=None)
        services = FakeServices(pgrep=done(0, "999\n"))
        record = self.finish(ctx, services)
        self.assertFalse(record["host"]["teardown"]["qemu_absent"])
        self.assertTrue(services.ran("pgrep"))
        self.assertTrue(ctx["vm"].exists())

    def test_live_cgroup_blocks_deletion(self):
        ctx = self.context()
        pathlib.Path(ctx["record"]["host"]["qemu"]["cgroup"]).mkdir()
        record = self.finish(ctx, FakeServices())
        self.assertFalse(record["host"]["teardown"]["cgroup_absent"])
        self.assertTrue(ctx["vm"].exists())

    def test_stop_failure_still_kills_and_verifies(self):
        proc = FakeProc(running=True, wait_times_out=True)
        ctx = self.context(proc=proc)
        record = self.finish(ctx, FakeServices(stop=subprocess.TimeoutExpired("systemctl", 30)))
        self.assertIn("stop_scope", record["step_errors"])
        self.assertEqual(len(proc.signals), 1)
        self.assertTrue(record["host"]["teardown"]["qemu_absent"])

    def test_record_write_failure_is_reported_not_raised(self):
        ctx = self.context()
        (ctx["evidence"] / "record.json").write_text("{}")
        with mock.patch.object(vm, "run", FakeServices()):
            vm.finish(ctx, vm.Steps())
        self.assertTrue(any("record.json not written" in f for f in ctx["failures"]))

    def test_missing_pid_without_launch_uses_name_search(self):
        ctx = self.context(pid=None, defined=False, with_files=False)
        services = FakeServices()
        record = self.finish(ctx, services)
        pattern = services.ran("pgrep")[0][-1]
        self.assertEqual(pattern, "gp-m0-case-0123abcd")
        self.assertTrue(record["complete"], record)


class LaunchWithStubs(Scratch):
    def test_launcher_output_is_not_an_undrained_pipe_and_failure_tears_down(self):
        seen = {}

        def popen(args, **kwargs):
            seen.update(kwargs, args=args)
            vm_dir = pathlib.Path(args[args.index("-pidfile") + 1]).parent
            (vm_dir / "qemu.pid").write_text("4242\n")
            return FakeProc(pid=4242, running=True)

        def tool(args, **kwargs):
            if args[0] == "bsdtar":
                kwargs["stdout"].write(b"kernel")
            return done(0)

        services = FakeServices()
        launch_runs = []

        def run(args, timeout=60, check=True):
            if args[0] in ("pgrep", "systemctl") or args[:4] == ["virsh", "-c", "qemu:///session", "list"] \
                    or "undefine" in args:
                return services(args, timeout, check)
            launch_runs.append(args)
            if args[0] == "xorriso":
                pathlib.Path(args[args.index("-o") + 1]).write_bytes(b"iso")
            return done(0, "  dev  disk vdb\n")

        evidence = self.root / "ev"
        evidence.mkdir()
        name = "gp-m0-case-0123abcd"
        ctx = {"name": name, "scope": f"{name}.scope", "vm": vm.VM_ROOT / name, "evidence": evidence,
               "record": {"name": name, "host": {}, "guest_telemetry": {}}, "failures": [], "proc": None,
               "started": 0.0}
        options = types.SimpleNamespace(seed=self.root, runtime=vm.MAX_RUNTIME)
        with mock.patch.object(vm, "sha256_file", return_value=vm.ISO_SHA256), \
                mock.patch.object(vm, "run", run), \
                mock.patch.object(vm.subprocess, "run", tool), \
                mock.patch.object(vm.subprocess, "Popen", popen), \
                mock.patch.object(vm, "check_enforcement",
                                  return_value=({"pid": 4242, "cmdline": [name], "cgroup": None}, ["no io.max"])):
            with self.assertRaises(RuntimeError):
                vm.launch(ctx, options)
            ctx["record"]["host"]["qemu"]["cgroup"] = str(self.cgroup_root / "gone.scope")
            vm.finish(ctx, vm.Steps())
        self.assertNotEqual(seen["stdout"], subprocess.PIPE)
        self.assertNotEqual(seen["stderr"], subprocess.PIPE)
        self.assertIn("RuntimeMaxSec=1795", seen["args"])
        self.assertEqual(ctx["proc"].poll(), -9)
        self.assertTrue(services.ran("stop"))
        record = json.loads((evidence / "record.json").read_text())
        self.assertTrue(record["host"]["teardown"]["vm_dir_absent"])
        self.assertIn("launcher_output", record["host"]["teardown"])


if __name__ == "__main__":
    unittest.main()
