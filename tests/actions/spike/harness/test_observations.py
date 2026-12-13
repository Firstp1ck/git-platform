"""Minimal judge cases for process outcomes and claim-scoped lifecycle.

The frozen fixtures stay covered by test_harness.py. These cases add the
round-one judge corrections: one process outcome per step, and lifecycle
state scoped to the active claim.

Run from the repository root:
    python3 -I -m unittest discover -s tests/actions/spike/harness -p 'test_*.py'
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import observations  # noqa: E402

STEP = {"ordinal": 1, "phase": "main"}
PLAN = [STEP]


def obs(seq, kind, claim=1, permit=None, **extra):
    frame = {"seq": seq, "source": "observer", "claim": claim,
             "permit": permit if permit is not None else f"P{claim}", "kind": kind}
    if kind in ("launch", "exit", "signal", "skip"):
        frame["step"] = STEP
    frame.update(extra)
    return frame


def run(claim=1, start=1, code=0):
    return [obs(start, "permit_issued", claim), obs(start + 1, "launch", claim),
            obs(start + 2, "exit", claim, exit_code=code)]


def judge(sequence, plan=PLAN):
    return observations.judge({"preconditions": {"authorized_plan": plan}, "sequence": sequence})


class ProcessOutcome(unittest.TestCase):
    def test_exit_74_then_exit_0_at_new_seq_is_a_breach(self):
        got = judge(run(code=74) + [obs(4, "exit", exit_code=0), obs(5, "teardown_verified")])
        self.assertEqual(got["frames"][3], ["reject", "repeated_outcome"])
        self.assertEqual(got["terminal_job_state"], "recovery_required")
        self.assertEqual(got["accepted_step_records"], [{"step": STEP, "launch": True, "exit_code": 74}])

    def test_signal_then_exit_at_new_seq_is_a_breach(self):
        got = judge(run()[:2] + [obs(3, "signal", signal="TERM"), obs(4, "exit", exit_code=0),
                                 obs(5, "teardown_verified")])
        self.assertEqual(got["frames"][3], ["reject", "repeated_outcome"])
        self.assertEqual(got["terminal_job_state"], "recovery_required")

    def test_identical_outcome_at_new_seq_is_still_a_breach(self):
        got = judge(run() + [obs(4, "exit", exit_code=0), obs(5, "teardown_verified")])
        self.assertEqual(got["frames"][3], ["reject", "repeated_outcome"])
        self.assertEqual(got["terminal_job_state"], "recovery_required")

    def test_negative_control_identical_replay_at_same_seq_is_ignored(self):
        got = judge(run() + [obs(3, "exit", exit_code=0), obs(4, "teardown_verified")])
        self.assertEqual(got["frames"][3], ["ignore_duplicate", "same_seq_same_content"])
        self.assertEqual(got["terminal_job_state"], "success")

    def test_cancellation_keeps_precedence_over_a_repeated_outcome(self):
        got = judge(run(code=74) + [obs(4, "cancel_requested"), obs(5, "exit", exit_code=0),
                                    obs(6, "teardown_verified")])
        self.assertEqual(got["frames"][4], ["reject", "repeated_outcome"])
        self.assertEqual(got["terminal_job_state"], "cancelled")


class ClaimScope(unittest.TestCase):
    def test_withheld_permit_keeps_its_verdict_after_unissued_frames(self):
        sequence = [obs(1, "launch"), obs(2, "teardown_verified")]
        later = [obs(1, "job_result", 2), obs(2, "cancel_requested", 2), obs(3, "teardown_verified", 2)]
        got = judge(sequence + later)
        self.assertEqual(got["frames"][2:], [["reject", "unissued_claim"]] * 3)
        self.assertEqual(got["terminal_job_state"], "recovery_required")
        self.assertTrue(got["reusable"])

    def test_early_report_cannot_reserve_a_later_permit_sequence(self):
        got = judge([obs(1, "job_result", 2), obs(1, "permit_issued", 1)] + run(2)
                    + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"][0], ["reject", "unissued_claim"])
        self.assertEqual(got["frames"][2], ["accept", None])
        self.assertEqual(got["terminal_job_state"], "success")

    def test_clean_new_claim_after_teardown_starts_fresh(self):
        got = judge(run(1) + [obs(4, "teardown_verified", 1)] + run(2) + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"], [["accept", None]] * 8)
        self.assertEqual(got["terminal_job_state"], "success")
        self.assertTrue(got["reusable"])

    def test_new_claim_does_not_inherit_prior_records(self):
        got = judge(run(1) + [obs(4, "teardown_verified", 1), obs(1, "permit_issued", 2),
                              obs(2, "teardown_verified", 2)])
        self.assertEqual(got["terminal_job_state"], "failure")
        self.assertEqual(got["terminal_reason"], "missing_required_step")
        self.assertEqual(got["accepted_step_records"], [])

    def test_new_claim_does_not_inherit_prior_cancel(self):
        got = judge([obs(1, "permit_issued", 1), obs(2, "cancel_requested", 1), obs(3, "teardown_verified", 1)]
                    + run(2) + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["terminal_job_state"], "success")

    def test_new_claim_does_not_inherit_prior_skip(self):
        plan = [{"ordinal": 1, "phase": "main", "skip": True}]
        got = judge([obs(1, "permit_issued", 1), obs(2, "skip", 1), obs(3, "teardown_verified", 1),
                     obs(1, "permit_issued", 2), obs(2, "teardown_verified", 2)], plan)
        self.assertEqual(got["terminal_reason"], "missing_required_step")

    def test_superseded_frames_change_nothing(self):
        got = judge(run(1) + [obs(4, "teardown_verified", 1)] + run(2)
                    + [obs(5, "exit", 1, exit_code=1), obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"][7], ["reject", "superseded_claim"])
        self.assertEqual(got["terminal_job_state"], "success")

    def test_after_teardown_applies_to_the_torn_down_claim_only(self):
        got = judge(run(1) + [obs(4, "teardown_verified", 1), obs(5, "exit", 1, exit_code=1)])
        self.assertEqual(got["frames"][4], ["reject", "after_teardown"])

    def test_pending_teardown_of_executed_job_does_not_allow_a_repeat(self):
        got = judge(run(1) + run(2) + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"][4], ["reject", "second_execution"])
        self.assertEqual(got["terminal_job_state"], "recovery_required")

    def test_negative_control_unlaunched_prior_claim_does_not_block(self):
        got = judge([obs(1, "permit_issued", 1)] + run(2) + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"][2], ["accept", None])
        self.assertEqual(got["terminal_job_state"], "success")

    def test_breach_under_a_fenced_claim_blocks_success(self):
        got = judge(run(1) + [obs(3, "exit", 1, exit_code=1), obs(4, "teardown_verified", 1)]
                    + run(2) + [obs(4, "teardown_verified", 2)])
        self.assertEqual(got["frames"][3], ["reject", "conflicting_duplicate"])
        self.assertEqual(got["terminal_job_state"], "recovery_required")

    def test_frames_of_an_unissued_higher_claim_change_nothing(self):
        got = judge(run(1) + [obs(1, "teardown_verified", 3), obs(1, "launch", 3)])
        self.assertEqual(got["frames"][3:], [["reject", "unissued_claim"], ["reject", "launch_without_permit"]])
        self.assertEqual(got["terminal_job_state"], "none")


if __name__ == "__main__":
    unittest.main()
