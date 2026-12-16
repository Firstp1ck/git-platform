"""M8 item 41: a fork pull request into a protected branch, from its first head to a verified merge."""

import json

from django.db import transaction

from hosting.models import ActionAttempt, ActionEvent, ActionRun, Pull

from .base import git
from .test_actions_m8_forks import PATH, ForkCase
from .test_reviews import key

WORKFLOW = """name: CI
on:
  pull_request:
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        n: [1, 2]
    steps:
      - run: echo test
  gated:
    if: false
    runs-on: ubuntu-latest
    steps:
      - run: echo gated
"""
FILTERED_PATH = ".github/workflows/filtered.yml"
FILTERED = """name: Filtered
on:
  pull_request:
    paths:
      - "src/**"
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - run: echo lint
"""


class ForkMergeCase(ForkCase):
    workflow = WORKFLOW
    extra_files = {FILTERED_PATH: FILTERED}

    def setUp(self):
        super().setUp()
        self.filtered_policy = self.approve(FILTERED_PATH)
        self.done(
            self.owner,
            self.url + "/merge-policy",
            branch="main",
            version="0",
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )

    def require(self, *jobs):
        required = self.actions_url + "/required_jobs"
        version = self.owner.get(required, {"branch": "main"}).json()["version"]
        self.done(self.owner, required, branch="main", version=str(version), jobs="\n".join(jobs), queue="false")

    def items(self):
        body = self.owner.get(self.detail + "/required_jobs").json()
        return {item["job"]: (item["status"], item["reason"]) for item in body["items"]}

    def blockers(self):
        return self.owner.get(self.detail + "/review").json()["blockers"]

    def current(self):
        """The pull request's pin as a writer submits it: generation, base and head."""
        pull = Pull.objects.get(number=1)
        revision = self.owner.get(self.detail + "/required_jobs").json()["revision"]
        return {
            "generation": str(pull.lifecycle.generation),
            "base_oid": revision["base_oid"],
            "head_oid": revision["head_oid"],
        }

    def approve_current(self):
        pin = self.current()
        self.approve_ok(pin["generation"], pin["head_oid"])
        return ActionRun.objects.order_by("-pk").first()

    def restore(self, head):
        """Publish a new fork revision whose head is an earlier commit."""
        git(self.copy, "update-ref", "refs/heads/main", head)
        generation = Pull.objects.get(number=1).lifecycle.generation
        self.done(self.member, self.detail + "/fork-revisions", **self.fork_fields(head, generation))
        self.process()

    def move_base(self, name="base.txt"):
        git(self.work, "checkout", "-q", "-B", "base-move", "origin/main")
        tip = self.commit_files({name: key()}, "base moves")
        git(self.work, "checkout", "-q", "-")
        return tip

    def merge(self, **extra):
        return self.post(self.owner, self.detail + "/merge", request_id=key(), method="merge", **self.current(), **extra)

    def run_cells(self, exit_codes=None):
        """Run every claimable job; `exit_codes` maps `job:n=value` or a job ID to an exit code."""
        exit_codes = exit_codes or {}
        while (claimed := self.claim(self.isolated, scope := next(self.scopes))) is not None:
            plan = claimed["plan"]
            cell = ",".join(f"{k}={v}" for k, v in sorted((plan.get("matrix") or {}).items()))
            code = exit_codes.get(f"{plan['job_id']}:{cell}", exit_codes.get(plan["job_id"], 0))
            with self.captureOnCommitCallbacks(execute=True):
                self.drive(self.isolated, claimed, scope, exit_code=code)


class ForkMergeTests(ForkMergeCase):
    def test_only_the_current_pair_counts_from_first_head_to_verified_merge(self):
        self.require(f"{PATH}:test")
        h1 = self.open_fork_pull()
        self.assertEqual(self.items(), {"test": ("missing", "no_run_for_revision")})
        self.assertIn("checks_required", self.blockers())

        # A run of H1 is still going when the fork publishes H2; its late success proves nothing.
        self.approve_current()
        late = self.claim(self.isolated, late_scope := next(self.scopes))
        h2 = self.revise()
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.isolated, late, late_scope)
        self.run_cells()
        self.assertEqual(ActionRun.objects.get().attempts.get().status, "succeeded")
        self.assertEqual(self.items()["test"][0], "missing")
        self.assertEqual(self.merge().status_code, 409)

        self.approve_current()
        self.run_cells()
        self.assertEqual(self.items(), {"test": ("success", "")})
        self.assertEqual(self.blockers(), [])

        # Restoring H1 is a new generation: H1's earlier success does not come back with it.
        self.restore(h1)
        self.assertEqual(self.current()["head_oid"], h1)
        self.assertEqual(self.items()["test"][0], "missing")
        self.approve_current()
        self.run_cells()
        self.assertEqual(self.items()["test"][0], "success")

        # A moved base is a new pair, and so is a reopened pull request.
        self.move_base()
        self.assertEqual(self.items()["test"][0], "missing")
        self.approve_current()
        self.run_cells()
        self.assertEqual(self.items()["test"][0], "success")
        generation = self.current()["generation"]
        self.done(self.owner, self.detail + "/state", generation=generation, state="closed")
        self.done(self.owner, self.detail + "/state", generation=generation, state="open")
        self.assertEqual(self.items()["test"][0], "missing")
        self.assertIn("checks_required", self.blockers())
        tested = self.approve_current()
        self.run_cells()
        self.assertEqual(self.blockers(), [])

        # The published commit has the tested parents and the tree independent Git plumbing builds.
        pin = self.current()
        self.assertEqual(pin["head_oid"], h1)
        resp = self.merge()
        self.assertEqual(resp.status_code, 200, resp.content)
        main = git(self.bare, "rev-parse", "refs/heads/main")
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", main).split(), [pin["base_oid"], h1])
        expected_tree = git(self.bare, "merge-tree", "--write-tree", pin["base_oid"], h1).splitlines()[0]
        self.assertEqual(git(self.bare, "rev-parse", f"{main}^{{tree}}"), expected_tree)
        self.assertEqual(git(self.bare, "rev-parse", f"{tested.source_commit}^{{tree}}"), expected_tree)
        self.assertNotIn(h2, git(self.bare, "rev-list", main))
        self.assertTrue(self.owner.get(self.url + "/merges/1").json()["result"]["verified"])

    def test_a_lost_rerun_reply_is_replayed_and_every_matrix_cell_counts(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        run = self.approve_current()
        self.run_cells({"test:n=2": 1})
        self.assertEqual(self.items()["test"], ("failure", "step_failed"))
        request_id = key()
        rerun = f"{self.actions_url}/runs/{run.pk}/rerun"
        replies = []
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                replies.append(
                    self.owner.post(
                        rerun, json.dumps({"request_id": request_id, "failed": True}), content_type="application/json"
                    )
                )
        self.assertEqual([r.status_code for r in replies], [200, 200], replies[0].content)
        self.assertEqual(replies[0].json(), replies[1].json())
        self.assertEqual(ActionAttempt.objects.filter(run=run).count(), 2)
        self.assertEqual(self.items()["test"][0], "pending")
        self.run_cells()
        self.assertEqual(self.items(), {"test": ("success", "")})
        self.assertEqual(self.blockers(), [])


class ForkMergeBlockedTests(ForkMergeCase):
    def assert_blocked(self):
        self.assertIn("checks_required", self.blockers())
        resp = self.merge()
        self.assertEqual((resp.status_code, resp.json()["code"]), (409, "merge_blocked"))

    def test_skipped_and_filtered_required_jobs_keep_the_merge_blocked(self):
        self.require(f"{PATH}:test", f"{PATH}:gated", f"{FILTERED_PATH}:lint")
        self.open_fork_pull()
        self.approve_current()
        self.run_cells()
        items = self.items()
        self.assertEqual(items["test"][0], "success")
        self.assertEqual(items["gated"][0], "skipped")
        self.assertEqual(items["lint"][0], "missing")
        self.assert_blocked()

    def test_a_conflicting_revision_never_runs(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        self.move_base("notes.txt")
        self.approve_current()
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["merge_conflict"])
        self.assertFalse(ActionRun.objects.exists())
        self.assertEqual(self.items()["test"][0], "missing")
        self.assertIn("checks_required", self.blockers())

    def test_a_revision_that_changes_the_workflow_is_not_planned(self):
        self.require(f"{PATH}:test")
        (self.work / PATH).write_text(WORKFLOW.replace("echo test", "echo changed"))
        self.open_fork_pull()
        self.approve_current()
        event = ActionEvent.objects.get(origin_op__startswith="fork_approval:")
        attempt = ActionAttempt.objects.get(pk=event.diagnostics[0]["attempt_id"])
        self.assertEqual((attempt.status, attempt.reason), ("rejected", "approval_fingerprint_mismatch"))
        self.assertFalse(attempt.jobs.exists())
        self.assert_blocked()

    def test_an_approval_from_before_a_new_revision_does_not_run_it(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        pin = self.current()
        resp = self.approve_revision(pin["generation"], pin["head_oid"])
        self.assertEqual(resp.status_code, 200, resp.content)
        with transaction.atomic():
            self.revise()
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["pull_generation_superseded"])
        self.assert_blocked()
