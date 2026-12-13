"""Offline checks for M0 evidence curation (summarize.py).

The cases drive the command line on synthetic ev-* directories, so they
judge the behaviour a maintainer relies on: inputs stay untouched, output
only goes to a new directory, incomplete input stops the run, sources stay
labelled and private host details never reach the curated files.

Run from the repository root:
    python3 -IB -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE / "summarize.py"
VM_DIR = "/mnt/SSD_NVME_4TB/Development/VMs/gp-m0-{label}-{vm_id}"
ISO = "/mnt/SSD_NVME_4TB/Development/Caches/git-platform-actions/archlinux-2026.12.01-x86_64.iso"
CGROUP = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/t3build.slice/gp-m0-{label}-{vm_id}.scope"
FOREIGN = "unrelated-private-vm"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def make_run(runs, label, record_label=None, export=None, diag=None, serial_lines=("GP-M0-GUEST-REPORT exit=0",),
             vm_id="0123abcd"):
    """Write one ev-<label> directory shaped like vm.py output."""
    record_label = record_label or label
    export = {"evidence/uid": b"0\n"} if export is None else export
    diag = {"profile.txt": b"cpus 2\n", "scenario.log": b"guest log\n"} if diag is None else diag
    ev = runs / f"ev-{label}"
    vm_dir = VM_DIR.format(label=record_label, vm_id=vm_id)
    for name, data in export.items():
        (ev / "export" / name).parent.mkdir(parents=True, exist_ok=True)
        (ev / "export" / name).write_bytes(data)
    for name, data in diag.items():
        (ev / "diagnostics" / "diag" / name).parent.mkdir(parents=True, exist_ok=True)
        (ev / "diagnostics" / "diag" / name).write_bytes(data)
    ev.mkdir(parents=True, exist_ok=True)
    (ev / "serial.log").write_bytes(b"boot\n" + "".join(f"{line}\n" for line in serial_lines).encode())
    record = {
        "name": f"gp-m0-{record_label}-{vm_id}",
        "label": record_label,
        "host": {
            "other_emulators_at_start": [FOREIGN],
            "t3_vm_check": {"exit": 0, "output": [f"  dev  disk sda (read-only): {ISO}",
                                                  f"  dev  disk vdb: {vm_dir}/out.img"]},
            "qemu_argv": ["/usr/bin/qemu-system-x86_64", "-serial", f"file:{vm_dir}/serial.log",
                          "-append", 'systemd.run="/bin/bash /mnt/check"'],
            "qemu": {"pid": 7, "exe": "/usr/bin/qemu-system-x86_64", "cgroup": CGROUP.format(label=record_label, vm_id=vm_id),
                     "limits": {"memory.max": "4294967296"}},
            "slice": {"io.max": "259:0 rbps=100000000"},
            "timed_out": False, "qemu_exit": 0, "wall_seconds": 11.5,
            "serial": {"bytes": 40, "sha256": "ab" * 32,
                       "report_lines": [{"offset": 5, "line": line} for line in serial_lines]},
            "export_disk_sha256": "cd" * 32, "diagnostics_disk_sha256": "ef" * 32,
            "teardown": {"qemu_absent": True, "scope_absent": True, "domain_absent": True, "vm_dir_absent": True},
        },
        "guest_telemetry": {
            "export": {"members": [{"name": n, "size": len(d), "sha256": sha(d)} for n, d in export.items()]},
            "diagnostics": {"members": [{"name": f"diag/{n}", "size": len(d), "sha256": sha(d)} for n, d in diag.items()]},
        },
        "classification": {"host": "independent", "guest_telemetry": "guest"},
        "failures": [],
    }
    (ev / "record.json").write_text(json.dumps(record, indent=2) + "\n")
    return ev


def tree(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Curation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="gp-m0-summarize-test-")
        self.root = pathlib.Path(self._tmp.name)
        self.runs = self.root / "runs-in"
        self.runs.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def curate(self, out):
        return subprocess.run([sys.executable, "-IB", str(SCRIPT), "--runs", str(self.runs), "--out", str(out)],
                              capture_output=True, text=True, timeout=30)

    def assert_rejected(self, out, needle):
        before = tree(self.runs)
        result = self.curate(out)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(needle, result.stderr)
        self.assertFalse(out.exists(), "a rejected curation must not create output")
        self.assertEqual(tree(self.runs), before, "inputs must stay untouched")
        self.assertEqual([p.name for p in self.root.iterdir() if p.name.startswith(".")], [], "staging left behind")

    def test_existing_output_is_refused_and_left_intact(self):
        make_run(self.runs, "runner-genuine")
        out = self.root / "out"
        keep = out / "runs" / "runner-genuine" / "hand-made.txt"
        keep.parent.mkdir(parents=True)
        keep.write_text("do not delete")
        result = self.curate(out)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists", result.stderr)
        self.assertEqual(keep.read_text(), "do not delete")
        self.assertEqual(tree(out), {"runs/runner-genuine/hand-made.txt": b"do not delete"})

    def test_output_inside_inputs_is_refused(self):
        make_run(self.runs, "runner-genuine")
        self.assert_rejected(self.runs / "curated", "overlap")

    def test_missing_record_is_rejected_not_skipped(self):
        make_run(self.runs, "runner-genuine")
        (self.runs / "ev-runner-cancel").mkdir()
        self.assert_rejected(self.root / "out", "ev-runner-cancel: record.json is missing")

    def test_malformed_and_incomplete_records_are_rejected(self):
        ev = make_run(self.runs, "runner-genuine")
        (ev / "record.json").write_text("{\"name\": ")
        self.assert_rejected(self.root / "out", "ev-runner-genuine: record.json is not JSON")
        record = {"name": "gp-m0-runner-genuine-0123abcd", "label": "runner-genuine", "host": {}}
        (ev / "record.json").write_text(json.dumps(record))
        self.assert_rejected(self.root / "out", "incomplete")

    def test_incomplete_runs_or_truncated_serial_cannot_enter_a_comparison(self):
        path = make_run(self.runs, "runner-genuine") / "record.json"
        original = path.read_bytes()
        for key, value in (("complete", False), ("hash_complete", False), ("report_lines_truncated", True)):
            with self.subTest(key=key):
                record = json.loads(original)
                target = record if key == "complete" else record["host"]["serial"]
                target[key] = value
                path.write_text(json.dumps(record))
                self.assert_rejected(self.root / key, "incomplete")

    def test_empty_input_is_rejected(self):
        self.assert_rejected(self.root / "out", "no ev-* directories")

    def test_ambiguous_labels_are_rejected(self):
        make_run(self.runs, "runner-genuine", record_label="runner-cancel")
        self.assert_rejected(self.root / "out", "disagrees with record label")

    def test_curation_preserves_case_label_characters(self):
        label = "Runner-po.exit_74"
        make_run(self.runs, label)
        out = self.root / "out"
        result = self.curate(out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((out / "runs" / label / "record.json").is_file())

    def test_attempt_suffix_label_is_accepted_and_recorded(self):
        make_run(self.runs, "r1-1", record_label="r1")
        out = self.root / "out"
        self.assertEqual(self.curate(out).returncode, 0)
        summary = json.loads((out / "summary.json").read_text())
        self.assertEqual(summary["runs"]["r1-1"]["provenance"]["record_label"], "r1")

    def test_suffix_label_colliding_with_another_record_is_rejected(self):
        make_run(self.runs, "act-genuine-a2", record_label="act-genuine")
        make_run(self.runs, "act-genuine", vm_id="4567cdef")
        self.assert_rejected(self.root / "out", "which another directory uses")

    def test_export_that_differs_from_host_digest_is_rejected(self):
        ev = make_run(self.runs, "runner-genuine")
        (ev / "export" / "evidence" / "uid").write_bytes(b"1001\n")
        self.assert_rejected(self.root / "out", "differs from the digest the host recorded")

    def test_unrecorded_export_file_is_rejected(self):
        ev = make_run(self.runs, "runner-genuine")
        (ev / "export" / "evidence" / "extra").write_bytes(b"x")
        self.assert_rejected(self.root / "out", "differ from recorded members")

    def test_unknown_private_path_is_rejected(self):
        ev = make_run(self.runs, "runner-genuine")
        record = json.loads((ev / "record.json").read_text())
        record["host"]["qemu_argv"].append("/home/someone/disk.img")
        (ev / "record.json").write_text(json.dumps(record))
        self.assert_rejected(self.root / "out", "unrecognized host path")

    def test_sources_are_attributed(self):
        make_run(self.runs, "runner-genuine")
        out = self.root / "out"
        self.assertEqual(self.curate(out).returncode, 0)
        entry = json.loads((out / "summary.json").read_text())["runs"]["runner-genuine"]
        self.assertEqual(set(entry["host_lifecycle"]),
                         {"qemu_exit", "timed_out", "wall_seconds", "limits", "teardown", "failures"})
        guest = entry["guest_supplied"]
        self.assertEqual(guest["serial"]["report_lines"], ["GP-M0-GUEST-REPORT exit=0"])
        self.assertEqual(guest["export"]["members"], [["evidence/uid", sha(b"0\n")]])
        self.assertNotIn("host", entry)

    def test_private_details_are_removed_and_layout_kept(self):
        ev = make_run(self.runs, "runner-genuine")
        out = self.root / "out"
        self.assertEqual(self.curate(out).returncode, 0)
        files = tree(out)
        for path, data in files.items():
            text = data.decode()
            with self.subTest(path=path):
                self.assertNotIn(FOREIGN, text)
                self.assertNotIn("other_emulators_at_start", text)
                self.assertNotIn("/mnt/SSD_NVME_4TB", text)
                self.assertNotIn("user-1000", text)
                self.assertNotIn(str(self.root), text)
        record = json.loads(files["runs/runner-genuine/record.json"])
        self.assertIn("  dev  disk vdb: <vm-root>/gp-m0-runner-genuine-0123abcd/out.img", record["host"]["t3_vm_check"]["output"])
        self.assertTrue(record["host"]["qemu"]["cgroup"].endswith("/t3build.slice/gp-m0-runner-genuine-0123abcd.scope"))
        self.assertIn('systemd.run="/bin/bash /mnt/check"', record["host"]["qemu_argv"])
        provenance = json.loads(files["summary.json"])["runs"]["runner-genuine"]["provenance"]
        self.assertEqual(provenance["raw_record_sha256"], sha((ev / "record.json").read_bytes()))

    def test_logs_are_not_copied(self):
        make_run(self.runs, "runner-genuine", diag={"profile.txt": b"p\n", "scenario.log": b"s\n",
                                                    "runner_diag/Worker_1.log": b"w\n"})
        out = self.root / "out"
        self.assertEqual(self.curate(out).returncode, 0)
        self.assertEqual(sorted(tree(out)), ["runs/runner-genuine/diag/profile.txt",
                                             "runs/runner-genuine/export/evidence/uid",
                                             "runs/runner-genuine/record.json", "summary.json"])

    def test_missing_guest_report_stays_missing(self):
        make_run(self.runs, "runner-po-memory-exhaustion", export={}, diag={}, serial_lines=())
        out = self.root / "out"
        self.assertEqual(self.curate(out).returncode, 0)
        entry = json.loads((out / "summary.json").read_text())["runs"]["runner-po-memory-exhaustion"]
        self.assertEqual(entry["guest_supplied"]["serial"]["report_lines"], [])
        self.assertEqual(entry["guest_supplied"]["claims"], {})

    def test_unreadable_export_is_not_an_empty_export(self):
        ev = make_run(self.runs, "sample", export={})
        path = ev / "record.json"
        record = json.loads(path.read_bytes())
        invalid = (None, {"error": "no readable tar"}, {"members": [{"name": "a", "refused": "link"}]})
        for index, export in enumerate(invalid):
            with self.subTest(export=export):
                record["guest_telemetry"]["export"] = export
                path.write_text(json.dumps(record))
                self.assert_rejected(self.root / f"out-{index}", "guest_telemetry.export")

    def test_duplicate_export_members_are_ambiguous(self):
        ev = make_run(self.runs, "sample")
        path = ev / "record.json"
        record = json.loads(path.read_bytes())
        members = record["guest_telemetry"]["export"]["members"]
        members.append(members[0])
        path.write_text(json.dumps(record))
        self.assert_rejected(self.root / "out", "duplicate member")

    def test_curation_is_deterministic_and_pairs_compare_channels(self):
        make_run(self.runs, "runner-genuine")
        make_run(self.runs, "runner-suppress-and-forge")
        make_run(self.runs, "act-genuine-a2", export={})
        make_run(self.runs, "act-suppress-and-forge-a2")
        first, second = self.root / "first", self.root / "second"
        self.assertEqual(self.curate(first).returncode, 0)
        self.assertEqual(self.curate(second).returncode, 0)
        self.assertEqual(tree(first), tree(second))
        pairs = json.loads((first / "summary.json").read_text())["boundary_pairs"]
        self.assertTrue(pairs["runner"]["identical_host_visible"])
        self.assertFalse(pairs["act"]["identical_host_visible"])
        self.assertEqual(list(pairs["act"]["differences"]), ["export"])
        self.assertEqual(pairs["runner"]["compared_channels"], ["qemu_exit", "timed_out", "report_lines", "export"])


if __name__ == "__main__":
    unittest.main()
