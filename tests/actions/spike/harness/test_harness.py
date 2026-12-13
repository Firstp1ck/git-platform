"""Focused checks for the M0 harness, each with a negative control.

Run from the repository root:
    python3 -I -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import copy
import hashlib
import json
import pathlib
import sys
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import observations  # noqa: E402
import verify_fixtures  # noqa: E402

SPIKE = HERE.parent
CASES = json.loads((SPIKE / "negative/observations.json").read_text())["cases"]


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
