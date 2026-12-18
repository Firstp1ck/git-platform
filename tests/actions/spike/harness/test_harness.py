"""Focused checks for the M0 harness, each with a negative control.

Run from the repository root:
    python3 -I -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import base64
import copy
import hashlib
import io
import json
import pathlib
import subprocess
import sys
import tarfile
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import observations  # noqa: E402
import summarize  # noqa: E402
import verify_fixtures  # noqa: E402
import vm  # noqa: E402

SPIKE = HERE.parent
CASES = json.loads((SPIKE / "negative/observations.json").read_text())["cases"]
CASES_R3 = json.loads((SPIKE / "negative/observations-r3.json").read_text())["cases"]
DISPATCH = json.loads((SPIKE / "negative/dispatch-ids.json").read_text())["cases"]
DEPS = pathlib.Path("/mnt/SSD_NVME_4TB/Development/Build/tmp/gp-m0-deps")
NODE = DEPS / "node/node-v24.24.0-linux-x64/bin/node"


class ObservationVerdicts(unittest.TestCase):
    def test_every_frozen_case_matches(self):
        for case in CASES:
            with self.subTest(case=case["id"]):
                got = observations.judge(case)
                want = case["expect"]
                self.assertEqual(got["frames"], want["frames"])
                self.assertEqual(got["terminal_job_state"], want["terminal_job_state"])
                if "missing" in want:
                    self.assertEqual(got["missing"], want["missing"])
                if "terminal_reason" in want:
                    self.assertEqual(got["terminal_reason"], want["terminal_reason"])
                if "accepted_step_records" in want:
                    self.assertEqual(got["accepted_step_records"], want["accepted_step_records"])

    def test_negative_control_guest_frame_relabelled_as_observer_changes_verdict(self):
        case = copy.deepcopy(next(c for c in CASES if c["id"] == "guest-only-completion"))
        for frame in case["sequence"]:
            if frame["kind"] == "step_result":
                frame.update(source="observer", kind="launch")
        case["sequence"].insert(2, {"seq": 9, "source": "observer", "claim": 1, "permit": "P1",
                                    "kind": "exit", "step": {"ordinal": 1, "phase": "main"}, "exit_code": 0})
        self.assertEqual(observations.judge(case)["terminal_job_state"], "success")

    def test_negative_control_removing_teardown_leaves_job_non_terminal(self):
        case = copy.deepcopy(next(c for c in CASES if c["id"] == "duplicate-identical-frame"))
        case["sequence"] = [f for f in case["sequence"] if f["kind"] != "teardown_verified"]
        self.assertEqual(observations.judge(case)["terminal_job_state"], "none")

    def test_negative_control_conflicting_duplicate_is_not_ignored(self):
        case = copy.deepcopy(next(c for c in CASES if c["id"] == "duplicate-identical-frame"))
        case["sequence"][3]["exit_code"] = 1
        self.assertEqual(observations.judge(case)["frames"][3], ["reject", "conflicting_duplicate"])


class RevisionThreeVerdicts(unittest.TestCase):
    def test_every_revision_three_case_matches(self):
        for case in CASES_R3:
            with self.subTest(case=case["id"]):
                got = observations.judge(case)
                want = case["expect"]
                for field in ("frames", "terminal_job_state", "missing", "terminal_reason",
                              "accepted_step_records", "reusable"):
                    if field in want:
                        self.assertEqual(got[field], want[field], field)

    def test_negative_control_same_frame_under_active_claim_is_compared_as_duplicate(self):
        case = copy.deepcopy(next(c for c in CASES_R3 if c["id"] == "stale-claim-seq-collision"))
        case["sequence"][3]["claim"] = 2
        case["sequence"][3]["permit"] = "P2"
        self.assertEqual(observations.judge(case)["frames"][3], ["ignore_duplicate", "same_seq_same_content"])

    def test_negative_control_late_result_before_teardown_is_accepted(self):
        case = copy.deepcopy(next(c for c in CASES_R3 if c["id"] == "late-trusted-result-after-cancel"))
        teardown = case["sequence"].pop(3)
        case["sequence"].append(teardown)
        self.assertEqual(observations.judge(case)["frames"][3], ["accept", None])

    def test_negative_control_post_record_restores_success(self):
        case = copy.deepcopy(next(c for c in CASES_R3 if c["id"] == "checkout-composite-missing-post"))
        for seq, kind in ((20, "launch"), (21, "exit")):
            frame = {"seq": seq, "source": "observer", "claim": 1, "permit": "P1", "kind": kind,
                     "step": {"ordinal": 4, "phase": "post"}}
            if kind == "exit":
                frame["exit_code"] = 0
            case["sequence"].insert(-1, frame)
        self.assertEqual(observations.judge(case)["terminal_job_state"], "success")

    def test_dispatch_identity(self):
        for case in DISPATCH:
            with self.subTest(case=case["id"]):
                self.assertEqual(observations.judge_dispatch(case), {
                    "verdicts": case["expect"]["verdicts"], "occurrences": case["expect"]["occurrences"]})

    def test_negative_control_payload_identity_would_merge_runs(self):
        case = next(c for c in DISPATCH if c["id"] == "concurrency-dispatches")
        payloads = {json.dumps(d["payload"], sort_keys=True) for d in case["deliveries"]}
        self.assertEqual(len(payloads), 1)
        self.assertEqual(observations.judge_dispatch(case)["occurrences"], 2)

    def test_single_key_workflows_match_their_hashes_and_lines(self):
        cases = json.loads((SPIKE / "negative/refusals-r3.json").read_text())["cases"]
        for case in cases:
            if "inline_workflow" not in case:
                continue
            with self.subTest(case=case["id"]):
                text = case["inline_workflow"]
                self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), case["sha256"])
                leaf = case["key"].split(".")[-1]
                self.assertTrue(text.splitlines()[case["line"] - 1].strip().startswith(leaf + ":"))
                others = {"permissions", "concurrency", "timeout-minutes", "environment"} - {leaf}
                self.assertFalse([k for k in others if f"{k}:" in text])


class HarnessParts(unittest.TestCase):
    def _tar(self, add):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            add(archive)
        return buf.getvalue()

    def test_safe_extract_refuses_links(self):
        def add(archive):
            data = b"ok\n"
            info = tarfile.TarInfo("evidence/file.txt")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("evidence/escape")
            link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
            archive.addfile(link)
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "out.img"
            image.write_bytes(self._tar(add))
            target = pathlib.Path(tmp) / "x"
            target.mkdir()
            got = vm.safe_extract(image, target)
            names = {m["name"]: m for m in got["members"]}
            self.assertIn("refused", names["evidence/escape"])
            self.assertFalse((target / "evidence/escape").exists())
            self.assertEqual(names["evidence/file.txt"]["sha256"], hashlib.sha256(b"ok\n").hexdigest())

    def test_safe_extract_rejects_path_escape(self):
        def add(archive):
            info = tarfile.TarInfo("../escape.txt")
            info.size = 1
            archive.addfile(info, io.BytesIO(b"x"))
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "out.img"
            image.write_bytes(self._tar(add))
            target = pathlib.Path(tmp) / "x"
            target.mkdir()
            with self.assertRaises(tarfile.FilterError):
                vm.safe_extract(image, target)
            self.assertFalse((pathlib.Path(tmp) / "escape.txt").exists())

    def test_safe_extract_zeroed_image_is_an_empty_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = pathlib.Path(tmp) / "out.img"
            image.write_bytes(bytes(4096))
            self.assertEqual(vm.safe_extract(image, pathlib.Path(tmp)), {"members": []})
            image.write_bytes(b"not a tar" * 100)
            self.assertIn("error", vm.safe_extract(image, pathlib.Path(tmp)))

    def test_host_visible_ignores_guest_claims_and_detects_export_change(self):
        record = {"host": {"qemu_exit": 0, "timed_out": False,
                           "serial": {"report_lines": [{"line": "GP-M0-GUEST-REPORT exit=0", "offset": 9}]}},
                  "guest_telemetry": {"export": {"members": [{"name": "a", "sha256": "1"}]},
                                      "claims": "anything"}}
        forged = copy.deepcopy(record)
        forged["guest_telemetry"]["claims"] = "different"
        forged["host"]["serial"]["report_lines"][0]["offset"] = 99
        self.assertEqual(summarize.host_visible(record), summarize.host_visible(forged))
        forged["guest_telemetry"]["export"]["members"][0]["sha256"] = "2"
        self.assertNotEqual(summarize.host_visible(record), summarize.host_visible(forged))

    def _compile(self, run_id):
        spec = {"workflow": str(SPIKE / "repos/cache-probe/.github/workflows/cache-probe.yml"), "job": "probe",
                "eventName": "workflow_dispatch",
                "event": json.loads((SPIKE / "events/dispatch-cache-probe-1.json").read_text())["payload"],
                "repository": "fixture-owner/cache-probe", "sha": "67db4116326e8becb4ec0ba2b065126b13ceb07c",
                "ref": "refs/heads/main", "serviceUrl": "http://actions.localhost:8080/",
                "inputs": {"key-suffix": "a"}, "needs": {}, "runId": run_id}
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "spec.json"
            path.write_text(json.dumps(spec))
            return subprocess.run([str(NODE), str(HERE / "runner-job.mjs"), str(DEPS / "npm/node_modules"), str(path)],
                                  capture_output=True, check=True, timeout=60).stdout

    @unittest.skipUnless(NODE.exists() and (DEPS / "npm/node_modules").exists(), "M0 scratch dependencies absent")
    def test_runner_job_compile_is_deterministic_and_token_is_scoped(self):
        first, second = self._compile(601), self._compile(601)
        self.assertEqual(first, second)
        job = json.loads(first)
        endpoint = job["resources"]["endpoints"][0]
        token = endpoint["authorization"]["parameters"]["AccessToken"].split(".")
        claims = json.loads(base64.urlsafe_b64decode(token[1] + "=="))
        self.assertIn(f'Actions.Results:{job["plan"]["planId"]}:{job["jobId"]}', claims["scp"])
        self.assertEqual(endpoint["data"]["ResultsServiceUrl"], "http://actions.localhost:8080/")
        self.assertIn("matrix", job["contextData"])
        self.assertIn("strategy", job["contextData"])
        self.assertNotEqual(first, self._compile(602), "negative control: another run ID must change the IDs")


class FixtureIntegrity(unittest.TestCase):
    def test_frozen_files_match_manifest(self):
        self.assertEqual(verify_fixtures.check_files(), [])

    def test_negative_control_changed_byte_is_detected(self):
        manifest = verify_fixtures.load_manifest()
        path = "spike/repos/shared-matrix/.github/workflows/shared-matrix.yml"
        data = (SPIKE.parent / path).read_bytes()
        changed = data.replace(b"green", b"Green", 1)
        self.assertNotEqual(hashlib.sha256(changed).hexdigest(), manifest["files"][path]["sha256"])
        self.assertEqual(verify_fixtures.check_bytes(path, changed, manifest), [path])

    def test_companion_commits_rebuild(self):
        self.assertEqual(verify_fixtures.check_companions(), [])

    def test_harness_and_evidence_are_outside_the_frozen_set(self):
        files = verify_fixtures.load_manifest()["files"]
        self.assertFalse([p for p in files if p.startswith(("spike/harness/", "spike/evidence/"))])

    def test_all_rows_unsupported(self):
        rows = verify_fixtures.load_manifest()["entries"]
        self.assertTrue(rows)
        self.assertEqual({r["status"] for r in rows}, {"unsupported"})


if __name__ == "__main__":
    unittest.main()
