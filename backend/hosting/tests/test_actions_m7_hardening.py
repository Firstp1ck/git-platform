"""M7 hardening: graph evaluation stays within the evaluator's output bound."""

import itertools

from django.test import override_settings

from hosting.models import ActionAttempt, ActionJob

from . import test_actions_m5 as m5
from .test_landing import LandingCase

WORKFLOW_PATH = ".github/workflows/fan.yml"
BLOB = "x" * (900 * 1024)


def fan(job_id, cells):
    values = ", ".join(str(n) for n in range(cells))
    return f"""  {job_id}:
    needs: big
    runs-on: ubuntu-latest
    strategy:
      matrix:
        n: [{values}]
        blob: ["${{{{ needs.big.outputs.blob }}}}"]
    steps:
      - run: echo {job_id}
"""


WORKFLOW = (
    """name: Fan
on:
  workflow_dispatch:
jobs:
  big:
    runs-on: ubuntu-latest
    outputs:
      blob: ${{ steps.s.outputs.blob }}
    steps:
      - id: s
        run: echo big
"""
    + fan("wide", 10)
    + fan("one", 2)
    + fan("two", 2)
)


class GraphReportBoundTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        commit = self.commit_files({WORKFLOW_PATH: WORKFLOW}, "add fan workflow")
        self.policy = self.approve(WORKFLOW_PATH, commit)
        self.commit = commit
        _pool, self.token = self.enroll()
        self.scopes = (f"m7-fan-{n}" for n in itertools.count())

    def test_cells_repeating_a_large_output_fail_the_job_and_the_rest_are_deferred(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt = ActionAttempt.objects.get(run_id=resp.json()["id"])
        with self.captureOnCommitCallbacks(execute=True):
            job = self.poll(self.token, scope := next(self.scopes))
            self.assertEqual(job["plan"]["job_id"], "big")
            self.drive(self.token, job, scope, job_outputs={"blob": BLOB})
        rows = {}
        for row in ActionJob.objects.filter(attempt=attempt):
            rows.setdefault(row.job_id, []).append((row.status, row.reason))
        # Ten 900 KiB cells (9 MiB, past the evaluator's 8 MiB output) exceed one job's 3 MiB report;
        # the job fails instead of the run stalling on an evaluator error.
        self.assertEqual(rows["wide"], [("failed", "graph_too_large")])
        # Two cells each fit alone but not together; both were decided in later rounds.
        self.assertEqual(sorted(s for s, _r in rows["one"]), ["waiting", "waiting"])
        self.assertEqual(sorted(s for s, _r in rows["two"]), ["waiting", "waiting"])
