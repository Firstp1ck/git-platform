"""Offline checks that case reruns cannot destroy data or mix earlier state.

Every check works in a fresh directory beneath the scratch base and touches
nothing else. No guest, workflow, seed build or network is involved: the
shell scripts run only with GP_M0_PREFLIGHT_ONLY=1 and an exported `mkdir`
tripwire, and seed.main runs with its build step replaced.

Run from the repository root:
    python3 -IB -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import case_args  # noqa: E402
import seed  # noqa: E402

SPIKE = HERE.parent
BASE = pathlib.Path(case_args.BASE)
ORIGINAL = "77c9bcb9b30860325f8444f0917f6385c4464d8e"
TRIPWIRE = {"BASH_FUNC_mkdir%%": "() { echo past-preflight >&2; exit 97; }"}
N = '{"define-matrix":{"result":"success","outputs":{"colors":"[\\"red\\", \\"green\\", \\"blue\\"]"}}}'


def scratch_root(test):
    if not BASE.is_dir():
        test.skipTest(f"{BASE} is not available")
    root = pathlib.Path(tempfile.mkdtemp(prefix="gp-m0-scratch-test-", dir=BASE))
    test.addCleanup(shutil.rmtree, root)
    return root


def plan(run, *argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.dict(os.environ, {"GP_M0_RUN": str(run)}), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = case_args.main(list(argv))
    values = dict(line.split("=", 1) for line in out.getvalue().splitlines())
    return rc, values, err.getvalue()


def tree(path):
    return sorted((str(p.relative_to(path)), p.read_bytes() if p.is_file() else None) for p in path.rglob("*"))


RUNNER = ("runner", "L", "boundary", "genuine.yml", "probe", "dispatch-boundary.json")


class PreflightArguments(unittest.TestCase):
    def setUp(self):
        self.run = scratch_root(self)

    def assertRefused(self, *argv, reason=""):
        rc, values, err = plan(self.run, *argv)
        self.assertEqual(rc, 2, values)
        self.assertEqual(values, {})
        self.assertIn(reason, err)

    def test_readme_cases_still_validate_and_create_nothing(self):
        before = tree(self.run)
        cases = [
            RUNNER,
            ("runner", "runner-po-exit-74", "process-outcomes", "process-outcomes.yml", "exit-74",
             "dispatch-process-outcomes.json", "deadline=220", "runtime=280"),
            ("runner", "runner-cancel", "process-outcomes", "process-outcomes.yml", "inherited-output",
             "dispatch-process-outcomes.json", "cancel=8000"),
            ("runner", "runner-lifecycle", "lifecycle", "lifecycle.yml", "lifecycle", "push-lifecycle.json", "git=lifecycle"),
            ("runner", "runner-sm-produce-artifacts", "shared-matrix", "shared-matrix.yml", "produce-artifacts",
             "push-shared-matrix.json", "runid=500", 'matrix={"color":"green"}', "needs=" + N),
            ("runner", "runner-origin-cache", "cache-probe", "cache-probe.yml", "probe", "dispatch-cache-probe-1.json",
             "runid=701", "origin=http://git.fixture.invalid:8080/"),
            ("act", "act-genuine-a2", "boundary", "dispatch-boundary.json", "workflow_dispatch", "-W",
             ".github/workflows/genuine.yml", "--no-cache-server"),
        ]
        for argv in cases:
            with self.subTest(label=argv[1]):
                rc, values, err = plan(self.run, *argv)
                self.assertEqual(rc, 0, err)
                self.assertEqual(values["work"], f"{self.run}/case-{argv[1]}")
                self.assertEqual(values["evidence"], f"{self.run}/ev-{argv[1]}")
        rc, values, _ = plan(self.run, *cases[4])
        self.assertEqual(json.loads(values["needs"]), json.loads(N))
        self.assertEqual(values["matrix"], '{"color":"green"}')
        self.assertEqual((values["state_dir"], values["workspace"]), ("", ""))
        self.assertEqual(tree(self.run), before)

    def test_option_names_outside_the_allowlist_are_refused(self):
        for option in ("PATH=/x", "here=/tmp", "run=/", "work=/", "node=/bin/sh", "IFS=x", "label=other", "state_dir=/"):
            with self.subTest(option=option):
                self.assertRefused(*RUNNER, option, reason="unknown option")

    def test_malformed_and_repeated_options_are_refused(self):
        for options in (["runid"], ["runid=1", "runid=2"], ["inputs=[]"], ["inputs={"], ["matrix=[1]"],
                        ["needs=null"], ["inputs=" + json.dumps({"x": "y" * 70000})], ["cancel=0"],
                        ["deadline="], ["runtime="], ["deadline=1766"], ["runtime=1766"],
                        ["deadline=-1"], ["runtime=7201"], ["runid=1e3"], ["cancel= 5"],
                        ["origin=http://h/x"], ["origin=http://h:8080/\nx"], ["origin=file:///etc/"],
                        ["git=../repos/lifecycle"], ["git=nope"]):
            with self.subTest(options=options):
                self.assertRefused(*RUNNER, *options)

    def test_labels_and_fixture_names_stay_bounded_and_inside_the_spike(self):
        for label in ("", "../x", "a/b", ".hidden", "-x", "x" * 65, "a b", "a\nb"):
            with self.subTest(label=label):
                self.assertRefused("runner", label, *RUNNER[2:], reason="label")
        for position, value in ((2, ".."), (2, "../spike/repos/boundary"), (2, "nope"),
                                (3, "../../../events/push-lifecycle.json"), (3, "genuine.json"), (3, "absent.yml"),
                                (4, "a b"), (4, "x;y"), (5, "../repos/boundary"), (5, "absent.json"), (5, "x.yml")):
            argv = list(RUNNER)
            argv[position] = value
            with self.subTest(argv=argv):
                self.assertRefused(*argv)

    def test_existing_case_or_evidence_is_refused_and_left_intact(self):
        for name in ("case-L", "ev-L"):
            with self.subTest(name=name):
                target = self.run / name
                target.mkdir()
                (target / "keep").write_text("prior evidence")
                self.assertRefused(*RUNNER, reason="nothing was removed")
                self.assertEqual((target / "keep").read_text(), "prior evidence")
                shutil.rmtree(target)
        (self.run / "ev-L").symlink_to(self.run / "missing")
        self.assertRefused(*RUNNER, reason="already exists")

    def test_run_root_must_be_a_real_gp_m0_child_of_the_scratch_base(self):
        link = BASE / (self.run.name + "-link")
        link.symlink_to(self.run)
        self.addCleanup(link.unlink)
        for run in ("relative/gp-m0-x", str(BASE), str(BASE / "other"), str(self.run / "gp-m0-nested"),
                    str(BASE / "gp-m0-x" / ".." / "gp-m0-y"), "/tmp/gp-m0-run", str(link)):
            with self.subTest(run=run):
                rc, values, err = plan(run, *RUNNER)
                self.assertEqual((rc, values), (2, {}), err)

    def test_workspace_must_be_a_real_tree_beneath_the_run_root_or_fixture_repos(self):
        outside = pathlib.Path(tempfile.mkdtemp(dir=self.run.parent, prefix="gp-m0-scratch-test-outside-"))
        self.addCleanup(shutil.rmtree, outside)
        inside = self.run / "inputs" / "ws"
        inside.mkdir(parents=True)
        (inside / "f").write_text("x")
        rc, values, err = plan(self.run, *RUNNER, f"workspace={inside}")
        self.assertEqual((rc, values.get("workspace")), (0, str(inside)), err)
        rc, values, _ = plan(self.run, *RUNNER, f"workspace={SPIKE / 'repos' / 'lifecycle'}")
        self.assertEqual(rc, 0)
        (self.run / "inputs" / "link").symlink_to(outside)
        (self.run / "inputs" / "ws-with-link").mkdir()
        (self.run / "inputs" / "ws-with-link" / "passwd").symlink_to("/etc/passwd")
        for value in (str(outside), "inputs/ws", str(self.run / "inputs" / "link"), str(self.run / "inputs" / "ws-with-link"),
                      str(self.run), f"{inside}/../ws", "/etc"):
            with self.subTest(workspace=value):
                self.assertRefused(*RUNNER, f"workspace={value}")

    def test_act_arguments_cannot_inject_extra_lines(self):
        base = ("act", "L", "boundary", "dispatch-boundary.json")
        self.assertRefused(*base)
        self.assertRefused(*base, "workflow_dispatch\n--privileged")
        self.assertRefused(*base, *(["-v"] * 65))
        self.assertRefused(*base, "")


class StateTransfer(unittest.TestCase):
    """state=LABEL reads the earlier case's recorded double state and never writes to it."""

    def setUp(self):
        self.run = scratch_root(self)
        self.prev = self.run / "ev-prev"
        self.state = self.prev / "diagnostics/diag/double-state"
        (self.state / "blobs").mkdir(parents=True)
        (self.state / "state.json").write_text('{"nextId": 2}')
        (self.prev / "record.json").write_text("{}")

    def test_state_resolves_to_the_earlier_cases_recorded_double_state(self):
        before = tree(self.run)
        rc, values, err = plan(self.run, *RUNNER, "state=prev")
        self.assertEqual((rc, values.get("state_dir")), (0, str(self.state)), err)
        self.assertEqual(tree(self.run), before)

    def test_old_path_form_and_unsafe_labels_are_refused(self):
        for value in (str(self.state), "../ev-prev", "L", "", ".prev"):
            with self.subTest(state=value):
                rc, values, _ = plan(self.run, *RUNNER, f"state={value}")
                self.assertEqual((rc, values), (2, {}))

    def test_unfinished_or_missing_earlier_case_is_refused(self):
        (self.prev / "record.json").unlink()
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)
        self.assertEqual(plan(self.run, *RUNNER, "state=absent")[0], 2)
        (self.prev / "record.json").write_text("{}")
        shutil.rmtree(self.state)
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)

    def test_links_and_special_files_in_the_state_path_are_refused(self):
        outside = scratch_root(self)
        (outside / "state.json").write_text("{}")
        shutil.rmtree(self.state)
        self.state.symlink_to(outside)
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)
        self.state.unlink()
        shutil.rmtree(self.prev / "diagnostics")
        (self.prev / "diagnostics").symlink_to(outside)
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)
        (self.prev / "diagnostics").unlink()
        self.state.mkdir(parents=True)
        (self.state / "blobs").symlink_to("/etc")
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)
        (self.state / "blobs").unlink()
        os.mkfifo(self.state / "fifo")
        self.assertEqual(plan(self.run, *RUNNER, "state=prev")[0], 2)


class ScriptPreflight(unittest.TestCase):
    def setUp(self):
        self.run = scratch_root(self)

    def script(self, name, run, *argv):
        env = {**os.environ, "GP_M0_RUN": str(run), "GP_M0_PREFLIGHT_ONLY": "1", **TRIPWIRE}
        result = subprocess.run(["bash", str(HERE / name), *argv], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotIn("past-preflight", result.stderr)
        self.assertNotEqual(result.returncode, 97)
        return result

    def test_tripwire_is_inherited_by_the_script_shell(self):
        env = {**os.environ, **TRIPWIRE}
        result = subprocess.run(["bash", "-c", "mkdir x"], env=env, capture_output=True, text=True, timeout=10,
                                cwd=self.run)
        self.assertEqual(result.returncode, 97)
        self.assertFalse((self.run / "x").exists())

    def test_valid_cases_stop_after_preflight_without_creating_the_run_root(self):
        absent = self.run.parent / (self.run.name + "-absent")
        for name, argv in (("run_case.sh", RUNNER[1:]),
                           ("act_case.sh", ("L", "boundary", "dispatch-boundary.json", "workflow_dispatch"))):
            with self.subTest(script=name):
                result = self.script(name, absent, *argv)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"work={absent}/case-L\n", result.stdout)
                self.assertFalse(os.path.lexists(absent))

    def test_scripts_refuse_an_existing_case_and_leave_it_intact(self):
        (self.run / "case-L").mkdir()
        (self.run / "case-L" / "keep").write_text("prior")
        for name, argv in (("run_case.sh", RUNNER[1:]),
                           ("act_case.sh", ("L", "boundary", "dispatch-boundary.json", "workflow_dispatch"))):
            with self.subTest(script=name):
                result = self.script(name, self.run, *argv)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, "")
                self.assertEqual(tree(self.run), [("case-L", None), ("case-L/keep", b"prior")])

    def test_scripts_refuse_injected_variables(self):
        result = self.script("run_case.sh", self.run, *RUNNER[1:], "work=/")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown option", result.stderr)


class SeedAssembly(unittest.TestCase):
    def setUp(self):
        self.root = scratch_root(self)
        self.scenario = self.root / "seed" / "scenario"
        self.scenario.mkdir(parents=True)
        (self.scenario / "deadline").write_text("180\n")
        self.inputs = self.root / "inputs"
        self.inputs.mkdir()

    def add(self, item, roots=None):
        seed.add_file(item, self.scenario, [self.inputs] if roots is None else roots)

    def main(self, *argv):
        with mock.patch.object(seed, "build", side_effect=AssertionError("seed build must not run")):
            with self.assertRaises(SystemExit) as raised, contextlib.redirect_stdout(io.StringIO()):
                seed.main(list(argv))
        return str(raised.exception.code)

    def test_files_and_trees_are_copied_into_the_scenario(self):
        (self.inputs / "job.json").write_text("{}")
        (self.inputs / "a=b").write_text("eq")
        tree_dir = self.inputs / "git" / "fixture-owner" / "r.git"
        tree_dir.mkdir(parents=True)
        (tree_dir / "HEAD").write_text("ref")
        self.add(f"{self.inputs / 'job.json'}=job.json")
        self.add(f"{self.inputs / 'a=b'}=sub/eq")
        self.add(f"{self.inputs / 'git'}=git")
        self.assertEqual((self.scenario / "job.json").read_text(), "{}")
        self.assertEqual((self.scenario / "sub/eq").read_text(), "eq")
        self.assertEqual((self.scenario / "git/fixture-owner/r.git/HEAD").read_text(), "ref")

    def test_destinations_must_be_new_plain_relative_names(self):
        (self.inputs / "f").write_text("x")
        for dest in ("../escape", "/abs", "a/../b", ".hidden", "", "a//b", "deadline", "/".join("a" * 9)):
            with self.subTest(dest=dest):
                with self.assertRaises(seed.Refused):
                    self.add(f"{self.inputs / 'f'}={dest}")
        self.assertEqual((self.scenario / "deadline").read_text(), "180\n")
        self.assertFalse((self.root / "seed" / "escape").exists())
        self.add(f"{self.inputs / 'f'}=once")
        with self.assertRaises(seed.Refused):
            self.add(f"{self.inputs / 'f'}=once")

    def test_sources_must_be_real_regular_trees_beneath_an_allowed_root(self):
        outside = scratch_root(self)
        (outside / "secret").write_text("host")
        (self.inputs / "link").symlink_to(outside / "secret")
        (self.inputs / "dirlink").symlink_to(outside)
        (self.inputs / "tree").mkdir()
        (self.inputs / "tree" / "passwd").symlink_to("/etc/passwd")
        os.mkfifo(self.inputs / "fifo")
        (self.scenario / "inner").write_text("seed")
        for src in (outside / "secret", self.inputs / "link", self.inputs / "dirlink" / "secret",
                    self.inputs / "tree", self.inputs / "fifo", self.inputs / "missing", self.inputs):
            with self.subTest(src=src):
                with self.assertRaises(seed.Refused):
                    self.add(f"{src}=x")
        with self.assertRaises(seed.Refused):
            self.add(f"{self.scenario / 'inner'}=x", roots=[self.root])
        self.assertFalse(os.path.lexists(self.scenario / "x"))

    def test_a_source_swapped_to_a_link_after_the_check_is_not_followed(self):
        (self.inputs / "f").write_text("x")
        real_check = seed.check_tree

        def swap(root, what):
            real_check(root, what)
            if what == "--file source":
                os.unlink(root)
                os.symlink("/etc/passwd", root)

        with mock.patch.object(seed, "check_tree", side_effect=swap), self.assertRaises(seed.Refused):
            self.add(f"{self.inputs / 'f'}=f")
        self.assertTrue((self.scenario / "f").is_symlink())

    def test_existing_output_is_refused_and_left_intact(self):
        out = self.root / "seed"
        message = self.main("--scenario", str(HERE / "scenarios/runner"), "--out", str(out))
        self.assertIn("already exists", message)
        self.assertEqual((self.scenario / "deadline").read_text(), "180\n")
        link = self.root / "link"
        link.symlink_to(self.root / "inputs")
        self.assertIn("symlink", self.main("--scenario", str(HERE / "scenarios/runner"), "--out", str(link / "new")))
        self.assertFalse((self.inputs / "new").exists())
        self.assertIn("--allow-root", self.main("--scenario", str(HERE / "scenarios/runner"), "--out",
                                                str(self.root / "new"), "--file", "/etc/passwd=x"))
        self.assertIn("--scenario", self.main("--scenario", str(self.inputs), "--out", str(self.root / "new")))
        self.assertIn("--deadline", self.main("--scenario", str(HERE / "scenarios/runner"), "--out",
                                              str(self.root / "new"), "--deadline", "0"))
        self.assertFalse((self.root / "new").exists())

    def test_seed_and_guest_share_the_deadline_limit(self):
        out = self.root / "fresh"
        args = ["--scenario", str(HERE / "scenarios/runner"), "--out", str(out), "--deadline"]
        self.assertIn("--deadline", self.main(*args, "1766"))
        self.assertFalse(out.exists())
        with mock.patch.object(seed, "build") as build, contextlib.redirect_stdout(io.StringIO()):
            seed.main([*args, "1765"])
        self.assertEqual(build.call_args.args[0].deadline, 1765)

    def test_failed_build_removes_only_the_seed_it_created(self):
        (self.root / "sibling").write_text("keep")
        out = self.root / "fresh"

        def partial(options, path):
            (path / "partial").write_text("x")
            raise seed.Refused("simulated failure")

        with mock.patch.object(seed, "build", side_effect=partial), self.assertRaises(SystemExit):
            seed.main(["--scenario", str(HERE / "scenarios/runner"), "--out", str(out)])
        self.assertFalse(os.path.lexists(out))
        self.assertEqual((self.root / "sibling").read_text(), "keep")

    def test_act_archive_needs_the_full_pinned_digest(self):
        pinned = seed.pinned_act_sha256()
        self.assertEqual(pinned, json.loads((SPIKE / "evidence/pins.json").read_text())["act"]["sha256"])
        self.assertRegex(pinned, r"^[0-9a-f]{64}$")
        prefix_only = self.root / "pins.json"
        prefix_only.write_text(json.dumps({"act": {"sha256": pinned[:8]}}))
        with self.assertRaises(seed.Refused):
            seed.pinned_act_sha256(prefix_only)
        archive = self.root / "act.tar.gz"
        archive.write_bytes(b"synthetic act archive")
        import hashlib
        digest = hashlib.sha256(b"synthetic act archive").hexdigest()
        seed.check_digest(archive, digest)
        with self.assertRaises(seed.Refused):
            seed.check_digest(archive, digest[:-1] + ("0" if digest[-1] != "0" else "1"))


class OriginalHarnessControls(unittest.TestCase):
    """Run the exact defective lines of the original harness against owned scratch only."""

    def original(self, name):
        result = subprocess.run(["git", "-C", str(SPIKE), "show", f"{ORIGINAL}:tests/actions/spike/harness/{name}"],
                                capture_output=True, text=True, timeout=20)
        if result.returncode:
            self.skipTest(f"original {name} is not available: {result.stderr.strip()}")
        return result.stdout

    def line(self, text, start):
        found = [line for line in text.splitlines() if line.startswith(start)]
        self.assertEqual(len(found), 1, start)
        return found[0]

    def test_original_declare_loop_let_options_overwrite_any_variable(self):
        loop = self.line(self.original("run_case.sh"), 'for kv in "$@"; do declare')
        result = subprocess.run(["bash", "-c", f'work=safe; {loop}; echo "$work"', "_", "work=/victim"],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.stdout.strip(), "/victim")
        self.assertEqual(plan(scratch_root(self), *RUNNER, "work=/victim")[0], 2)

    def test_original_rerun_deleted_the_earlier_case_and_state_directory(self):
        root = scratch_root(self)
        text = self.original("run_case.sh")
        self.assertIn('rm -rf "$work"', text)
        state_block = text[text.index('if [ -n "$state" ] && [ -d "$run/ev-$label'):]
        state_block = state_block[:state_block.index("fi\n") + 3]
        (root / "case-L").mkdir()
        (root / "case-L" / "keep").write_text("prior")
        (root / "unrelated").mkdir()
        (root / "unrelated" / "keep").write_text("caller data")
        (root / "ev-L/diagnostics/diag/double-state").mkdir(parents=True)
        script = f'run={root} label=L state={root}/unrelated\nwork=$run/case-$label\nrm -rf "$work"\n{state_block}'
        subprocess.run(["bash", "-c", script], check=True, timeout=10)
        self.assertFalse((root / "case-L").exists())
        self.assertFalse((root / "unrelated" / "keep").exists())

    def test_original_seed_removed_an_existing_output_and_checked_an_act_prefix(self):
        text = self.original("seed.py")
        self.assertIn("if o.out.exists():\n        shutil.rmtree(o.out)", text)
        constant = self.line(text, "ACT_SHA256 = ").split('"')[1]
        self.assertLess(len(constant), 64)


if __name__ == "__main__":
    unittest.main()
