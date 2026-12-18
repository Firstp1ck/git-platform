"""Admission gate checks against the real pinned parser and compiler.

Each test runs parse.mjs or runner-job.mjs with the verified M0 scratch
dependencies. Nothing here executes workflow content or contacts a network.

Run from the repository root:
    python3 -I -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import json
import pathlib
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
SPIKE = HERE.parent
DEPS = pathlib.Path("/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps")
NODE = DEPS / "node/node-v24.24.0-linux-x64/bin/node"
MODULES = DEPS / "npm/node_modules"
NEGATIVE = SPIKE / "repos/negative/.github/workflows"
COLORS = {"define-matrix": {"outputs": {"colors": '["red", "green", "blue"]'}}}
PINNED_CHECKOUT = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"

# Workflows the pinned parser admitted before the gate covered conversion
# errors, runs-on shapes, triggers and local action references. Each maps
# to the refusals (path, reason) or template error the gate must report.
HEAD = "name: probe\non:\n  push:\njobs:\n  a:\n"
INVALID = {
    "missing-needs-target": (HEAD + "    runs-on: ubuntu-latest\n    needs: ghost\n    steps:\n      - run: echo\n",
                             [], "must contain at least one job with no dependencies"),
    "runs-on-sequence": (HEAD + "    runs-on: [ubuntu-latest]\n    steps:\n      - run: echo\n",
                         [("jobs.a.runs-on", "runs-on must be one literal mapped label in M0")], None),
    "runs-on-group": (HEAD + "    runs-on:\n      group: large\n    steps:\n      - run: echo\n",
                      [("jobs.a.runs-on", "runs-on must be one literal mapped label in M0")], None),
    "runs-on-expression": (HEAD + "    runs-on: ${{ github.event.label }}\n    steps:\n      - run: echo\n",
                           [("jobs.a.runs-on", "runs-on must be one literal mapped label in M0")], None),
    "schedule-without-mapping": (
        "name: probe\non: schedule\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n",
        [("on", "on must be a mapping of supported events in M0")], None),
    "schedule-event": (
        "name: probe\non:\n  schedule:\n    - cron: '0 0 * * *'\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo\n",
        [("on.schedule", "event schedule is not supported in M0")], None),
    "filtered-triggers": (
        "name: probe\non:\n  push:\n    branches: [main]\n  pull_request:\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo\n",
        [("on.push.branches", "event option branches is not supported in M0"),
         ("on.pull_request", "event pull_request is not supported in M0")], None),
    "dispatch-choice-input": (
        "name: probe\non:\n  workflow_dispatch:\n    inputs:\n      size:\n        type: choice\njobs:\n  a:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n",
        [("on.workflow_dispatch.inputs.size.type", "only string workflow_dispatch inputs are supported in M0")], None),
    "unreviewed-local-action": (
        HEAD + "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/other\n"
        "      - uses: ./.github/actions/digest-file/../post-recorder\n",
        [("jobs.a.steps[0].uses", "local action ./.github/actions/other is not a reviewed fixture action"),
         ("jobs.a.steps[1].uses",
          "local action ./.github/actions/digest-file/../post-recorder is not a reviewed fixture action")], None),
    "docker-action": (HEAD + "    runs-on: ubuntu-latest\n    steps:\n      - uses: docker://alpine\n",
                      [("jobs.a.steps[0].uses",
                        "docker://alpine has no reviewed mapping and no network lookup is allowed")], None),
}


def _available():
    return NODE.exists() and MODULES.exists()


def parse(path, outputs=None):
    args = [str(NODE), str(HERE / "parse.mjs"), str(MODULES), str(path)]
    with tempfile.TemporaryDirectory() as tmp:
        if outputs is not None:
            out = pathlib.Path(tmp) / "outputs.json"
            out.write_text(json.dumps(outputs))
            args.append(str(out))
        done = subprocess.run(args, capture_output=True, check=True, timeout=60)
    return json.loads(done.stdout)


def parse_text(text, name="probe.yml"):
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / name
        path.write_text(text)
        return parse(path)


def compile_job(workflow, job):
    spec = {"workflow": str(workflow), "job": job, "eventName": "workflow_dispatch", "event": {},
            "repository": "fixture-owner/negative", "sha": "0" * 40, "ref": "refs/heads/main",
            "serviceUrl": "http://actions.localhost:8080/", "runId": 7}
    with tempfile.TemporaryDirectory() as tmp:
        path = pathlib.Path(tmp) / "spec.json"
        path.write_text(json.dumps(spec))
        return subprocess.run([str(NODE), str(HERE / "runner-job.mjs"), str(MODULES), str(path)],
                              capture_output=True, timeout=60)


def refusal_pairs(result):
    return [(r["path"], r["reason"]) for r in result["refusals"]]


@unittest.skipUnless(_available(), "M0 scratch dependencies absent")
class PositiveFixtures(unittest.TestCase):
    def test_frozen_positive_workflows_are_admitted(self):
        negatives = {p.name for p in NEGATIVE.glob("*.yml")} - {"forged-success.yml"}
        for path in sorted(SPIKE.glob("repos/*/.github/workflows/*.yml")):
            if path.parent == NEGATIVE and path.name in negatives:
                continue
            with self.subTest(workflow=path.name):
                got = parse(path)
                self.assertEqual((got["parse_errors"], got["template_errors"], got["refusals"]), ([], [], []))
                self.assertTrue(got["admitted"])

    def test_shared_matrix_expands_from_recorded_outputs(self):
        got = parse(SPIKE / "repos/shared-matrix/.github/workflows/shared-matrix.yml", COLORS)
        self.assertEqual(got["triggers"], ["push", "workflow_dispatch"])
        jobs = {j["id"]: j for j in got["jobs"]}
        cells = [{"color": c} for c in ("red", "green", "blue")]
        for job in ("produce-artifacts", "consume-artifacts"):
            self.assertEqual(jobs[job]["matrix"]["cells"], cells)
        self.assertEqual([s.get("uses") for s in jobs["produce-artifacts"]["steps"]],
                         [None, "actions/upload-artifact@v4"])
        self.assertEqual(jobs["consume-artifacts"]["needs"], ["define-matrix", "produce-artifacts"])

    def test_reviewed_pins_match_the_frozen_action_pins(self):
        script = ("const m = await import(process.argv[1]);"
                  "console.log(JSON.stringify({remote: Object.fromEntries(m.REVIEWED_ACTIONS),"
                  " local: [...m.REVIEWED_LOCAL_ACTIONS]}))")
        done = subprocess.run([str(NODE), "--input-type=module", "-e", script, (HERE / "admission.mjs").as_uri()],
                              capture_output=True, check=True, timeout=60)
        pins = json.loads(done.stdout)
        manifest = json.loads((SPIKE.parent / "compatibility/manifest.json").read_text())
        frozen = {p["commit"] for p in manifest["action_pins"].values()}
        self.assertEqual(len(pins["remote"]), 4)
        self.assertLessEqual(set(pins["remote"].values()), frozen)
        self.assertNotIn("actions/checkout@v4", pins["remote"])
        self.assertEqual(sorted(pins["local"]), ["./.github/actions/digest-file", "./.github/actions/post-recorder"])


@unittest.skipUnless(_available(), "M0 scratch dependencies absent")
class NamedRefusals(unittest.TestCase):
    def test_frozen_refusal_cases_keep_their_diagnostics(self):
        cases = json.loads((SPIKE / "negative/refusals.json").read_text())["cases"]
        for case in cases:
            got = parse(SPIKE / "repos/negative" / case["workflow"])
            with self.subTest(case=case["id"]):
                self.assertFalse(got["admitted"])
                if "expect" in case:
                    want = case["expect"]
                    self.assertEqual([(r["path"], r["line"], r["reason"]) for r in got["refusals"]],
                                     [(want["path"], want["line"], want["reason"])])
                else:
                    self.assertEqual([(r["path"], r["line"]) for r in got["refusals"]],
                                     [(k["path"], k["line"]) for k in case["keys"]])

    def test_single_key_workflows_refuse_their_key_by_name(self):
        cases = json.loads((SPIKE / "negative/refusals-r3.json").read_text())["cases"]
        for case in cases:
            if "inline_workflow" not in case or case["id"] == "single-permissions-empty":
                continue
            with self.subTest(case=case["id"]):
                got = parse_text(case["inline_workflow"])
                self.assertEqual([(r["path"], r["line"]) for r in got["refusals"]], [(case["key"], case["line"])])

    def test_empty_permissions_fixture_and_its_pinned_variant(self):
        case = next(c for c in json.loads((SPIKE / "negative/refusals-r3.json").read_text())["cases"]
                    if c["id"] == "single-permissions-empty")
        original = parse_text(case["inline_workflow"])
        # The frozen fixture also names an unmapped checkout tag, so it is
        # refused for two reasons. The fixture stays as frozen.
        self.assertEqual(refusal_pairs(original), [
            ("permissions", "unsupported capability in M0"),
            ("jobs.bounded.steps[0].uses",
             "actions/checkout@v4 has no reviewed mapping and no network lookup is allowed")])
        variant = case["inline_workflow"].replace("actions/checkout@v4", PINNED_CHECKOUT)
        self.assertNotEqual(variant, case["inline_workflow"])
        pinned = parse_text(variant)
        self.assertEqual([(r["path"], r["line"]) for r in pinned["refusals"]], [("permissions", 5)])
        self.assertEqual((pinned["parse_errors"], pinned["template_errors"]), ([], []))


@unittest.skipUnless(_available(), "M0 scratch dependencies absent")
class GrammarGate(unittest.TestCase):
    def test_invalid_templates_are_refused(self):
        for name, (text, refusals, template_error) in INVALID.items():
            with self.subTest(case=name):
                got = parse_text(text)
                self.assertFalse(got["admitted"])
                self.assertEqual(refusal_pairs(got), refusals)
                if template_error:
                    self.assertTrue(any(template_error in e for e in got["template_errors"]), got["template_errors"])

    def test_negative_control_valid_twin_of_each_shape_is_admitted(self):
        twins = [
            HEAD + "    runs-on: ubuntu-latest\n    steps:\n      - run: echo\n",
            "name: probe\non:\n  workflow_dispatch:\n    inputs:\n      size:\n        description: d\n"
            "        required: true\n        type: string\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo\n",
            HEAD + "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./.github/actions/digest-file\n"
            "      - uses: ./.github/actions/post-recorder\n",
        ]
        for text in twins:
            with self.subTest(text=text):
                self.assertTrue(parse_text(text)["admitted"])


@unittest.skipUnless(_available(), "M0 scratch dependencies absent")
class CompilerGate(unittest.TestCase):
    def test_runner_job_refuses_what_parse_refuses(self):
        for workflow, job in ((NEGATIVE / "unmapped-label.yml", "windows"),
                              (NEGATIVE / "unsupported-on-skipped-branch.yml", "runs")):
            with self.subTest(workflow=workflow.name):
                done = compile_job(workflow, job)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, b"")
                self.assertIn(b"workflow not admitted", done.stderr)

    def test_runner_job_refuses_conversion_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "needs.yml"
            path.write_text(INVALID["missing-needs-target"][0])
            done = compile_job(path, "a")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(done.stdout, b"")
        self.assertIn(b"no dependencies", done.stderr)

    def test_negative_control_admitted_workflow_compiles(self):
        done = compile_job(NEGATIVE / "forged-success.yml", "forged")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["jobName"], "forged")


if __name__ == "__main__":
    unittest.main()
