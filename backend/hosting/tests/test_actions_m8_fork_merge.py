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
  workflow_dispatch:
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

    def approve_tested(self):
        """Approve the current revision and check its new run tests merge M = [base, head] as Git builds it."""
        pin, runs = self.current(), ActionRun.objects.count()
        run = self.approve_current()
        self.assertEqual(ActionRun.objects.count(), runs + 1)
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", run.source_commit).split(), [pin["base_oid"], pin["head_oid"]])
        self.assertEqual(git(self.bare, "rev-parse", f"{run.source_commit}^{{tree}}"), self.merge_tree(pin))
        return run

    def merge_tree(self, pin):
        return git(self.bare, "merge-tree", "--write-tree", pin["base_oid"], pin["head_oid"]).splitlines()[0]

    def assert_blocked(self, **pin):
        self.assertIn("checks_required", self.blockers())
        resp = self.merge(**pin)
        self.assertEqual((resp.status_code, resp.json()["code"]), (409, "merge_blocked"))

    def claim_cells(self):
        """Claim both cells of the `test` matrix, keyed by their `n`."""
        claims = {}
        for _ in range(2):
            claimed = self.claim(self.isolated, scope := next(self.scopes))
            claims[claimed["plan"]["matrix"]["n"]] = (claimed, scope)
        self.assertEqual(set(claims), {1, 2})
        return claims

    def finish(self, claim, exit_code=0):
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.isolated, *claim, exit_code=exit_code)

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

    def merge(self, **pin):
        return self.post(self.owner, self.detail + "/merge", request_id=key(), method="merge", **(self.current() | pin))

    def run_cells(self, exit_codes=None):
        """Run every claimable job and return their `job:cell` names, sorted.

        `exit_codes` maps a `job:n=value` name or a job ID to an exit code."""
        exit_codes, ran = exit_codes or {}, []
        while (claimed := self.claim(self.isolated, scope := next(self.scopes))) is not None:
            plan = claimed["plan"]
            cell = ",".join(f"{k}={v}" for k, v in sorted((plan.get("matrix") or {}).items()))
            code = exit_codes.get(f"{plan['job_id']}:{cell}", exit_codes.get(plan["job_id"], 0))
            with self.captureOnCommitCallbacks(execute=True):
                self.drive(self.isolated, claimed, scope, exit_code=code)
            ran.append(f"{plan['job_id']}:{cell}")
        return sorted(ran)


class ForkMergeTests(ForkMergeCase):
    def test_only_the_current_pair_counts_from_first_head_to_verified_merge(self):
        self.require(f"{PATH}:test")
        h1 = self.open_fork_pull()
        self.assertEqual(self.items(), {"test": ("missing", "no_run_for_revision")})
        self.assertIn("checks_required", self.blockers())

        # A run of H1 is still going when the fork publishes H2; its late success proves nothing.
        self.approve_tested()
        late = self.claim(self.isolated, late_scope := next(self.scopes))
        h2 = self.revise()
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.isolated, late, late_scope)
        self.assertEqual(len(self.run_cells()), 1)
        self.assertEqual(ActionRun.objects.get().attempts.get().status, "succeeded")
        self.assertEqual(self.items()["test"][0], "missing")
        self.assert_blocked()

        h2_pin = self.current()
        self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items(), {"test": ("success", "")})
        self.assertEqual(self.blockers(), [])

        # Restoring H1 is a new generation: H1's earlier success does not come back with it.
        self.restore(h1)
        self.assertEqual(self.current()["head_oid"], h1)
        self.assertEqual(self.items()["test"][0], "missing")
        # A merge naming the earlier H2 pin is refused for its old generation, though H2 passed.
        stale = self.merge(**h2_pin)
        self.assertEqual((stale.status_code, stale.json()["code"]), (409, "state_changed"))
        self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items()["test"][0], "success")
        self.assertEqual(self.blockers(), [])
        # With every check passing, the current generation and base with H2's head is still refused.
        stale_head = self.merge(head_oid=h2_pin["head_oid"])
        self.assertEqual((stale_head.status_code, stale_head.json()["code"]), (409, "revision_changed"))

        # A moved base is a new pair, and so is a reopened pull request.
        self.move_base()
        self.assertEqual(self.items()["test"][0], "missing")
        self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items()["test"][0], "success")
        generation = self.current()["generation"]
        self.done(self.owner, self.detail + "/state", generation=generation, state="closed")
        self.done(self.owner, self.detail + "/state", generation=generation, state="open")
        self.assertEqual(self.items()["test"][0], "missing")
        self.assertIn("checks_required", self.blockers())
        tested = self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.blockers(), [])

        # The published commit has the tested parents and the tree independent Git plumbing builds.
        pin = self.current()
        self.assertEqual(pin["head_oid"], h1)
        resp = self.merge()
        self.assertEqual(resp.status_code, 200, resp.content)
        main = git(self.bare, "rev-parse", "refs/heads/main")
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", main).split(), [pin["base_oid"], h1])
        expected_tree = self.merge_tree(pin)
        self.assertEqual(git(self.bare, "rev-parse", f"{main}^{{tree}}"), expected_tree)
        self.assertEqual(git(self.bare, "show", "-s", "--format=%P", tested.source_commit).split(), [pin["base_oid"], h1])
        self.assertEqual(git(self.bare, "rev-parse", f"{tested.source_commit}^{{tree}}"), expected_tree)
        self.assertNotIn(h2, git(self.bare, "rev-list", main))
        self.assertTrue(self.owner.get(self.url + "/merges/1").json()["result"]["verified"])

    def test_a_lost_rerun_reply_is_replayed_and_every_matrix_cell_counts(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        run = self.approve_tested()
        self.assertEqual(self.run_cells({"test:n=2": 1}), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items()["test"], ("failure", "step_failed"))
        cells = sorted((j.matrix_key, j.status) for j in run.attempts.get().jobs.exclude(matrix_key=""))
        self.assertEqual(cells, [('000:{"n":1}', "succeeded"), ('001:{"n":2}', "failed")])
        self.assert_blocked()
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
        self.assert_blocked()
        # A failed-only rerun reruns the whole matrix job, so both cells run again.
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items(), {"test": ("success", "")})
        self.assertEqual(self.blockers(), [])


class ForkMergeBlockedTests(ForkMergeCase):
    def test_a_skipped_required_job_alone_keeps_the_merge_blocked(self):
        self.require(f"{PATH}:test", f"{PATH}:gated")
        self.open_fork_pull()
        self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items(), {"test": ("success", ""), "gated": ("skipped", self.items()["gated"][1])})
        self.assert_blocked()

    def test_a_filtered_required_workflow_alone_keeps_the_merge_blocked(self):
        self.require(f"{PATH}:test", f"{FILTERED_PATH}:lint")
        self.open_fork_pull()
        self.approve_tested()
        self.assertEqual(self.run_cells(), ["test:n=1", "test:n=2"])
        self.assertEqual(self.items(), {"test": ("success", ""), "lint": ("missing", "no_run_for_revision")})
        self.assert_blocked()

    def test_each_matrix_cell_can_hold_the_merge(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        self.approve_tested()
        claims = self.claim_cells()
        self.finish(claims[2])
        self.assertEqual(self.items()["test"][0], "pending")
        self.assert_blocked()
        self.finish(claims[1], exit_code=1)
        self.assertEqual(self.items()["test"], ("failure", "step_failed"))
        self.assert_blocked()

    def test_a_run_on_another_ref_is_no_evidence(self):
        self.require(f"{PATH}:test")
        self.open_fork_pull()
        with self.captureOnCommitCallbacks(execute=True):
            dispatched = self.dispatch(self.policy["id"], client=self.owner)
        self.assertEqual(dispatched.status_code, 200, dispatched.content)
        self.run_all(self.standard)
        self.assertEqual(ActionRun.objects.get().attempts.get().status, "succeeded")
        self.assertEqual(self.items()["test"], ("missing", "no_run_for_revision"))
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
        resp = self.merge()
        self.assertEqual(resp.status_code, 409, resp.content)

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

    def test_a_revision_with_an_unsupported_key_is_not_planned(self):
        self.require(f"{PATH}:test")
        (self.work / PATH).write_text(
            WORKFLOW.replace("      - run: echo gated\n", "      - run: echo gated\n    services:\n      db:\n        image: postgres:17\n")
        )
        self.open_fork_pull()
        self.approve_current()
        event = ActionEvent.objects.get(origin_op__startswith="fork_approval:")
        attempt = ActionAttempt.objects.get(pk=event.diagnostics[0]["attempt_id"])
        self.assertEqual((attempt.status, attempt.reason), ("rejected", "validation_unsupported"))
        self.assertFalse(attempt.jobs.exists())
        self.assert_blocked()

    def test_a_revision_without_the_workflow_is_not_planned(self):
        self.require(f"{PATH}:test")
        (self.work / PATH).unlink()
        self.open_fork_pull()
        self.approve_current()
        self.assertEqual(self.reasons(origin_op__startswith="fork_approval:"), ["validation_error:workflow_not_found"])
        self.assertFalse(ActionRun.objects.exists())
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
