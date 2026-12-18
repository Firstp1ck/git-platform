"""M8b: queued merges publish only a candidate whose merge_group runs passed the required jobs."""

import tempfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction

from hosting import merges
from hosting.actions import events as actions_events
from hosting.actions.git_compat import _build_scoped_bare_view
from hosting.actions import requirements
from hosting.models import (
    ActionEvent,
    ActionJob,
    ActionRequirements,
    ActionRun,
    ActionSourcePin,
    MergeAttempt,
    MergeCandidate,
    MergePolicy,
    Pull,
    Repository,
)
from hosting.publication import Publication, locked

from .base import git
from .test_actions_m8_requirements import RequiredJobsCase
from .test_reviews import key

PATH = ".github/workflows/ci.yml"
WORKFLOW = """name: CI
on:
  pull_request:
  merge_group:
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        n: [1, 2]
    steps:
      - run: echo test
"""


class QueueCase(RequiredJobsCase):
    def setUp(self):
        super().setUp()
        self.commit = self.commit_files({PATH: WORKFLOW}, "queue ci")
        self.policy = self.approve(PATH, self.commit, version=1)
        self.set_rule(queue_only="true")
        self.require_ok(f"{PATH}:test", queue="true")

    def set_rule(self, **changes):
        self.write(
            self.policy_url,
            **{
                "branch": "main",
                "version": str(self.version),
                "protected": "true",
                "approvals": "0",
                "checks": "",
                "queue_only": "true",
                **changes,
            },
        )
        self.version = self.owner.get(self.required_url, {"branch": "main"}).json()["version"]

    def enqueue(self, method="merge"):
        """Pass the pull request's own checks, then submit it to the queue."""
        self.event()
        self.run_jobs()
        return self.write(self.detail + "/queue", method=method, generation="1", **self.revision())["id"]

    def process(self):
        with self.captureOnCommitCallbacks(execute=True):
            actions_events.process_events(repo=self.repo_row)

    def attempt(self, pk):
        return MergeAttempt.objects.get(pk=pk)

    def candidate(self, pk):
        return MergeCandidate.objects.get(attempt_id=pk)

    def private_refs(self):
        return git(self.bare, "for-each-ref", "--format=%(refname) %(objectname)", "refs/git-platform/queue/")

    def main(self):
        return git(self.bare, "rev-parse", "refs/heads/main")

    def queue_run(self, pk):
        return ActionRun.objects.get(event_name="merge_group", event_key=f"event:{self.candidate(pk).event_id}")


class QueueTests(QueueCase):
    def test_the_tested_candidate_is_the_published_commit(self):
        pk = self.enqueue()
        base = self.main()
        self.operate(limit=1)
        candidate = self.candidate(pk)
        self.assertEqual((self.attempt(pk).status, candidate.status), ("waiting", "testing"))
        self.assertEqual(self.private_refs(), f"refs/git-platform/queue/{pk} {candidate.candidate_oid}")
        self.assertEqual(
            candidate.logical_ref, f"refs/heads/gh-readonly-queue/main/pr-1-{self.revision()['head_oid']}"
        )
        event = ActionEvent.objects.get(pk=candidate.event_id)
        self.assertEqual(
            (event.event_name, event.action, event.ref, event.peeled_commit),
            ("merge_group", "checks_requested", candidate.logical_ref, candidate.candidate_oid),
        )
        self.assertEqual(git(self.bare, "rev-parse", f"{candidate.candidate_oid}^@").split(), [base, self.head])
        self.assertEqual(self.main(), base)
        detail = self.member.get(self.detail + "/required_jobs").json()["queue"]
        self.assertEqual(
            [(i["status"], i["reason"]) for i in detail["items"]], [("pending", "event_pending")]
        )

        # The event is not processed yet, so the entry waits without rebuilding its candidate.
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "waiting")
        self.assertEqual(MergeCandidate.objects.count(), 1)

        self.process()
        run = self.queue_run(pk)
        self.assertEqual(run.source_commit, candidate.candidate_oid)
        pin = ActionSourcePin.objects.get(event_id=candidate.event_id)
        self.assertEqual(
            (pin.ref, pin.commit_oid, pin.base_oid, pin.head_oid, pin.tree_oid),
            (candidate.logical_ref, candidate.candidate_oid, base, self.head, candidate.tree_oid),
        )
        plans = [job.plan for job in ActionJob.objects.filter(attempt__run=run)]
        self.assertTrue(plans)
        self.assertEqual({p["event_ref"] for p in plans}, {candidate.logical_ref})
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "waiting")

        self.run_jobs()
        self.operate(limit=1)
        attempt = self.attempt(pk)
        self.assertEqual(attempt.status, "merged")
        self.assertEqual((attempt.candidate_oid, attempt.tree_oid), (candidate.candidate_oid, candidate.tree_oid))
        self.assertEqual(self.main(), candidate.candidate_oid)
        self.assertEqual(self.candidate(pk).status, "used")
        self.operate()
        self.assertEqual(self.private_refs(), "")

    def test_a_squash_candidate_has_only_the_base_as_parent(self):
        pk = self.enqueue("squash")
        base = self.main()
        self.operate(limit=1)
        self.process()
        self.run_jobs()
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "merged")
        self.assertEqual(git(self.bare, "rev-parse", "main^@").split(), [base])
        self.assertEqual(self.main(), self.candidate(pk).candidate_oid)

    def test_a_failed_queue_check_blocks_the_entry(self):
        pk = self.enqueue()
        base = self.main()
        self.operate(limit=1)
        self.process()
        self.run_jobs({"test:n=2": 1})
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("did not pass", self.attempt(pk).reason)
        self.assertEqual(self.candidate(pk).status, "invalidated")
        self.assertEqual(self.main(), base)
        self.operate()
        self.assertEqual(self.private_refs(), "")

    def test_a_filtered_merge_group_run_counts_as_missing(self):
        self.commit = self.commit_files(
            {PATH: WORKFLOW.replace("  merge_group:\n", "  merge_group:\n    branches: [release]\n")}, "filter"
        )
        self.approve(PATH, self.commit, version=2)
        self.version = self.owner.get(self.required_url, {"branch": "main"}).json()["version"]
        pk = self.enqueue()
        self.operate(limit=1)
        self.process()
        event = ActionEvent.objects.get(pk=self.candidate(pk).event_id)
        self.assertEqual(event.diagnostics[0]["reason"], "merge_group_base_filtered:main")
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("did not pass", self.attempt(pk).reason)

    def test_a_policy_without_merge_group_disables_its_queue_checks(self):
        pk = self.enqueue()
        self.operate(limit=1)
        self.commit = self.commit_files({PATH: WORKFLOW.replace("  merge_group:\n", "")}, "drop merge_group")
        self.approve(PATH, self.commit, version=2)
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        items = requirements.queue_checks(rule, self.candidate(pk))
        self.assertEqual([(i["status"], i["reason"]) for i in items], [("disabled", "workflow_disabled")])

    def test_a_moved_base_ends_the_entry_and_its_candidate(self):
        pk = self.enqueue()
        self.operate(limit=1)
        self.commit_files({"base.txt": "moved\n"}, "move base")
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "stale")
        self.assertEqual(self.candidate(pk).status, "invalidated")
        # An event processed after its candidate ended runs nothing.
        self.process()
        event = ActionEvent.objects.get(pk=self.candidate(pk).event_id)
        self.assertEqual(event.diagnostics, [{"reason": "queue_candidate_inactive"}])
        self.assertFalse(ActionRun.objects.filter(event_name="merge_group").exists())

    def test_cancelling_the_entry_invalidates_its_candidate(self):
        pk = self.enqueue()
        self.operate(limit=1)
        resp = self.post(self.owner, f"{self.attempts}/{pk}/cancel", request_id=key())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.candidate(pk).status, "invalidated")
        self.operate()
        self.assertEqual(self.private_refs(), "")

    def test_a_rule_change_during_the_checks_blocks_the_entry(self):
        pk = self.enqueue()
        self.operate(limit=1)
        self.process()
        self.run_jobs()
        self.write(
            self.policy_url,
            branch="main",
            version=str(self.version),
            protected="true",
            approvals="0",
            checks="lint",
            queue_only="true",
        )
        self.write(self.detail + "/checks", generation="1", **self.revision(), status="success", name="lint")
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("branch rule changed", self.attempt(pk).reason)
        self.assertEqual(self.candidate(pk).status, "invalidated")

    def test_removing_the_required_jobs_ends_an_existing_candidate(self):
        pk = self.enqueue()
        self.operate(limit=1)
        self.require_ok("", queue="false")
        self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("branch rule changed", self.attempt(pk).reason)
        self.assertEqual(self.candidate(pk).status, "invalidated")

    def test_the_final_check_sees_a_queue_rerun_after_verification(self):
        pk = self.enqueue()
        self.operate(limit=1)
        self.process()
        self.run_jobs()
        run_attempt = self.queue_run(pk).attempts.get()
        verify = Publication.verify_commit
        reran = []

        def verify_then_rerun(work, attempt):
            verify(work, attempt)
            if not reran:
                reran.append(self.rerun(run_attempt).status_code)

        with patch.object(Publication, "verify_commit", verify_then_rerun):
            self.operate(limit=1)
        self.assertEqual(reran, [200])
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("queue checks changed", self.attempt(pk).reason)

    def test_an_interrupted_publication_uses_the_existing_recovery(self):
        pk = self.enqueue()
        base = self.main()
        self.operate(limit=1)
        self.process()
        self.run_jobs()
        with patch.object(Publication, "publish", side_effect=OSError("lost")):
            self.operate(limit=1)
        # No ref moved, so the proof finds the target at its base and ends the attempt.
        attempt = self.attempt(pk)
        self.assertEqual(attempt.status, "failed")
        self.assertEqual(self.candidate(pk).status, "used")
        self.assertEqual(self.main(), base)

    def test_a_target_too_long_for_a_queue_ref_is_blocked(self):
        pk = self.enqueue()
        with patch.object(merges, "_logical_ref", return_value="refs/heads/" + "x" * 245):
            self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertIn("too long", self.attempt(pk).reason)
        self.assertEqual(self.private_refs(), "")

    def test_evidence_lost_while_building_the_candidate_blocks_it(self):
        pk = self.enqueue()
        pr_attempt = ActionRun.objects.get(event_name="pull_request").attempts.get()
        prepare = Publication.prepare

        def prepare_then_rerun(work, attempt, revision):
            prepare(work, attempt, revision)
            self.assertEqual(self.rerun(pr_attempt).status_code, 200)

        with patch.object(Publication, "prepare", prepare_then_rerun):
            self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "blocked")
        self.assertFalse(MergeCandidate.objects.exists())
        self.assertFalse(ActionEvent.objects.filter(event_name="merge_group").exists())

    def test_a_crash_before_the_candidate_is_recorded_leaves_nothing_behind(self):
        pk = self.enqueue()
        with patch.object(MergeCandidate.objects, "create", side_effect=OSError("crash")):
            self.operate(limit=1)
        self.assertEqual(self.attempt(pk).status, "failed")
        self.assertFalse(MergeCandidate.objects.exists())
        self.assertFalse(ActionEvent.objects.filter(event_name="merge_group").exists())
        self.assertNotEqual(self.private_refs(), "")
        self.operate()
        self.assertEqual(self.private_refs(), "")

    def test_fork_pull_requests_and_hybrid_repositories_are_held(self):
        # Patching the pull request or mode would also change how its comparison is read, so the
        # queue step is asked directly.
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")

        def held(pk, hybrid=False):
            attempt = MergeAttempt.objects.select_related("pull").get(pk=pk)
            with locked(Repository.objects.get(pk=self.repo_row.pk)) as work:
                if hybrid:
                    work.repo.mode_record.mode = "hybrid"
                return not merges._queue_ready(work, attempt, None, rule)

        fork = self.enqueue()
        with patch.object(Pull, "external", property(lambda _pull: True)):
            self.assertTrue(held(fork))
        hybrid = self.write(self.detail + "/queue", method="merge", generation="1", **self.revision())["id"]
        self.assertTrue(held(hybrid, hybrid=True))
        for pk in (fork, hybrid):
            self.assertEqual(self.attempt(pk).status, "blocked")
            self.assertIn("fork pull requests", self.attempt(pk).reason)
        self.assertFalse(MergeCandidate.objects.exists())

    def test_queue_checks_need_their_own_trigger_and_a_queue_only_rule(self):
        line = "has no enabled policy that runs on merge_group"
        self.commit = self.commit_files({PATH: WORKFLOW.replace("  merge_group:\n", "")}, "drop trigger")
        self.approve(PATH, self.commit, version=2)
        self.version = self.owner.get(self.required_url, {"branch": "main"}).json()["version"]
        self.require_ok(f"{PATH}:test")
        resp = self.require(f"{PATH}:test", queue="true")
        self.error(resp, 400, "invalid_input")
        self.assertIn(line, resp.json()["detail"])
        self.error(self.require(f"{PATH}:test", queue="yes"), 400, "invalid_input")
        resp = self.require("", queue="true")
        self.error(resp, 400, "invalid_input")
        self.assertIn("at least one required job", resp.json()["detail"])
        self.set_rule(queue_only="false")
        resp = self.require(f"{PATH}:test", queue="true")
        self.error(resp, 400, "invalid_input")
        self.assertIn("merges only through the queue", resp.json()["detail"])

    def test_hybrid_repositories_cannot_turn_on_queue_checks(self):
        rule = MergePolicy.objects.select_related("repo__mode_record").get(repo=self.repo_row, branch="main")
        rule.repo.mode_record.mode = "hybrid"
        with self.assertRaisesMessage(Exception, "not available for Hybrid repositories"):
            requirements.require(rule, None, f"{PATH}:test", rule.version, queue=True)

    def test_the_queue_verdict_waits_only_while_nothing_failed(self):
        candidate = SimpleNamespace(event_id=None)
        for statuses, verdict in (
            (["success"], "success"),
            (["success", "success"], "success"),
            (["pending", "success"], "pending"),
            (["pending", "failure"], "failure"),
            (["missing", "success"], "failure"),
            (["stale"], "failure"),
        ):
            with (
                self.subTest(statuses=statuses),
                patch.object(requirements, "queue_checks", return_value=[{"status": x} for x in statuses]),
            ):
                self.assertEqual(requirements.queue_verdict(None, candidate), verdict)

    def test_immediate_merges_stay_off_while_queue_checks_are_on(self):
        self.assertTrue(self.owner.get(self.required_url, {"branch": "main"}).json()["queue"])
        resp = self.post(
            self.owner,
            self.policy_url,
            request_id=key(),
            branch="main",
            version=str(self.version),
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )
        self.error(resp, 409, "requirements_present")
        self.assertIn("queue checks", resp.json()["detail"])
        self.require_ok(f"{PATH}:test")
        self.assertFalse(self.owner.get(self.required_url, {"branch": "main"}).json()["queue"])
        self.set_rule(queue_only="false")


class QueueOrderTests(QueueCase):
    def pull_into(self, base, head, text):
        """Open a pull request from a new `head` branch into `base`; returns its detail URL."""
        git(self.work, "fetch", "origin", base)
        git(self.work, "checkout", "-B", head, "FETCH_HEAD")
        (self.work / f"{head.replace('/', '-')}.txt").write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", text)
        git(self.work, "push", "origin", f"HEAD:refs/heads/{head}")
        git(self.work, "checkout", "main")
        self.request.update(base=base, head=head, request_id=key())
        return self.pulls + f"/{self.create()['number']}"

    def queue(self, detail):
        revision = self.member.get(detail + "/required_jobs").json()["revision"]
        resp = self.post(
            self.owner,
            detail + "/queue",
            request_id=key(),
            method="merge",
            generation="1",
            base_oid=revision["base_oid"],
            head_oid=revision["head_oid"],
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["id"]

    def test_a_waiting_front_keeps_its_place_and_lets_other_targets_merge(self):
        first = self.enqueue()
        later_detail = self.pull_into("main", "feat/later", "later")
        self.event(number=2)
        self.run_jobs()
        later = self.queue(later_detail)
        git(self.bare, "update-ref", "refs/heads/dev", self.main())
        other = self.queue(self.pull_into("dev", "feat/dev", "dev"))
        self.assertLess(first, later)
        self.assertLess(later, other)
        # The oldest target goes first: with room for one dispatch, only main's front gets a candidate.
        self.operate(limit=1)
        self.assertTrue(MergeCandidate.objects.filter(attempt_id=first).exists())
        self.assertEqual(self.attempt(other).status, "waiting")
        self.operate(limit=5)
        # main's front waits for its checks; the entry behind it is never dispatched, and dev merges.
        self.assertEqual(self.attempt(first).status, "waiting")
        self.assertEqual(self.attempt(later).status, "waiting")
        self.assertFalse(MergeCandidate.objects.filter(attempt_id=later).exists())
        self.assertEqual(self.attempt(other).status, "merged")

    def test_turning_off_queue_checks_ends_the_candidate_and_other_targets_still_merge(self):
        first = self.enqueue()
        git(self.bare, "update-ref", "refs/heads/dev", self.main())
        other = self.queue(self.pull_into("dev", "feat/dev", "dev"))
        self.operate(limit=1)
        self.assertTrue(MergeCandidate.objects.filter(attempt_id=first).exists())
        # The same jobs stay required for pull requests; only the queue checks are turned off.
        self.require_ok(f"{PATH}:test", queue="false")
        self.operate(limit=5)
        self.assertEqual(self.attempt(first).status, "blocked")
        self.assertIn("branch rule changed", self.attempt(first).reason)
        self.assertEqual(self.candidate(first).status, "invalidated")
        self.assertEqual(self.attempt(other).status, "merged")


class QueueSqlTests(QueueCase):
    def test_sql_keeps_candidates_and_queue_checks_consistent(self):
        pk = self.enqueue()
        self.operate(limit=1)
        candidate = self.candidate(pk)
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        with self.assertRaisesMessage(IntegrityError, "actions_queue_policy"), transaction.atomic():
            MergePolicy.objects.filter(pk=rule.pk).update(queue_only=False)
        with self.assertRaisesMessage(IntegrityError, "merge_candidate_keep"), transaction.atomic():
            MergeCandidate.objects.filter(pk=pk).delete()
        for change in (
            {"candidate_oid": "a" * 40},
            {"tree_oid": "a" * 40},
            {"base_oid": "a" * 40},
            {"head_oid": "a" * 40},
            {"logical_ref": "refs/heads/other"},
            {"rule_version": 99},
            {"status": "testing", "repo_id": Repository.objects.create(owner=self.repo_row.owner, name="x").pk},
            {"event_id": ActionEvent.objects.exclude(pk=candidate.event_id).first().pk},
            {"created_at": datetime(2000, 1, 1, tzinfo=UTC)},
            {"attempt_id": pk + 1000},
        ):
            with self.subTest(change=change), self.assertRaisesMessage(IntegrityError, "merge_candidate_update"):
                with transaction.atomic():
                    MergeCandidate.objects.filter(pk=pk).update(**change)
        # A queued attempt of a queue-checked rule reaches publication only with its used candidate.
        attempt = MergeAttempt.objects.filter(pk=pk)
        for oid in (candidate.candidate_oid, "b" * 40):
            with self.subTest(oid=oid), self.assertRaisesMessage(IntegrityError, "merge_candidate_publish"):
                with transaction.atomic():
                    attempt.update(status="publishing", candidate_oid=oid, tree_oid=candidate.tree_oid)
        with transaction.atomic():
            MergeCandidate.objects.filter(pk=pk).update(status="used")
            for oid, tree in (("b" * 40, candidate.tree_oid), (candidate.candidate_oid, "b" * 40)):
                with (
                    self.subTest(oid=oid, tree=tree),
                    self.assertRaisesMessage(IntegrityError, "merge_candidate_publish"),
                    transaction.atomic(),
                ):
                    attempt.update(status="publishing", candidate_oid=oid, tree_oid=tree)
            attempt.update(status="publishing", candidate_oid=candidate.candidate_oid, tree_oid=candidate.tree_oid)
            with self.assertRaisesMessage(IntegrityError, "merge_candidate_update"), transaction.atomic():
                MergeCandidate.objects.filter(pk=pk).update(status="testing")
            transaction.set_rollback(True)
        with transaction.atomic():
            MergeCandidate.objects.filter(pk=pk).update(status="invalidated")
            with self.assertRaisesMessage(IntegrityError, "merge_candidate_update"), transaction.atomic():
                MergeCandidate.objects.filter(pk=pk).update(status="used")
            transaction.set_rollback(True)
        replace = (
            "INSERT OR REPLACE INTO hosting_mergecandidate(attempt_id, repo_id, base_oid, head_oid, tree_oid,"
            " candidate_oid, logical_ref, rule_version, event_id, status, created_at)"
            " SELECT attempt_id, repo_id, base_oid, head_oid, tree_oid, candidate_oid, logical_ref, rule_version,"
            " event_id, status, created_at FROM hosting_mergecandidate WHERE attempt_id=%s"
        )
        with (
            self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute(replace, [pk])
        with (
            self.assertRaisesMessage(IntegrityError, "actions_requirements_queue_update"),
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute("UPDATE hosting_actionrequirements SET queue=2")

    def test_sql_refuses_publication_without_a_candidate_and_bad_candidates(self):
        pk = self.enqueue()
        attempt = MergeAttempt.objects.filter(pk=pk)
        with self.assertRaisesMessage(IntegrityError, "merge_candidate_publish"), transaction.atomic():
            attempt.update(status="publishing", candidate_oid="a" * 40, tree_oid="b" * 40)
        self.operate(limit=1)
        good = self.candidate(pk)
        event = ActionEvent.objects.get(pk=good.event_id)
        fields = {
            f: getattr(good, f)
            for f in ("repo_id", "base_oid", "head_oid", "tree_oid", "candidate_oid", "logical_ref", "rule_version")
        }
        # Re-insert under the same attempt after moving the original row aside is impossible
        # (no deletes), so each insert names this attempt and is refused for its own reason.
        with connection.cursor() as cursor:
            cursor.execute("DROP TRIGGER merge_candidate_keep")
        try:
            with transaction.atomic():
                MergeCandidate.objects.filter(pk=pk).delete()
                for change in (
                    {"status": "used"},
                    {"tree_oid": "x" * 40},
                    {"candidate_oid": "c" * 40},
                    {"base_oid": "c" * 40},
                    {"head_oid": "c" * 40},
                    {"logical_ref": good.logical_ref + "x"},
                    {"rule_version": good.rule_version + 1},
                    {"repo_id": Repository.objects.create(owner=self.repo_row.owner, name="y").pk},
                ):
                    with (
                        self.subTest(change=change),
                        self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"),
                        transaction.atomic(),
                    ):
                        MergeCandidate.objects.create(attempt_id=pk, event=event, **{**fields, **change})
                for name, value in (
                    ("event_name", "push"),
                    ("origin_op", f"queue:{pk + 1}"),
                    ("ref", "refs/heads/main"),
                    ("peeled_commit", "d" * 40),
                    ("repo", Repository.objects.create(owner=self.repo_row.owner, name="z")),
                ):
                    other = actions_events.capture_sql_event(
                        **{
                            "repo": event.repo,
                            "event_name": "merge_group",
                            "action": "checks_requested",
                            "origin_op": f"queue:{pk}",
                            "occurrence": 1 + len(name),
                            "ref": event.ref,
                            "peeled_commit": event.peeled_commit,
                            "force_capture": True,
                            name: value,
                        }
                    )
                    with (
                        self.subTest(event=name),
                        self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"),
                        transaction.atomic(),
                    ):
                        MergeCandidate.objects.create(attempt_id=pk, event=other, **fields)
                # The repository and logical ref must match the attempt even when the event agrees.
                elsewhere = Repository.objects.create(owner=self.repo_row.owner, name="w")
                for occurrence, (event_fields, change) in enumerate(
                    (
                        ({"repo": elsewhere}, {"repo_id": elsewhere.pk}),
                        ({"ref": good.logical_ref + "x"}, {"logical_ref": good.logical_ref + "x"}),
                    ),
                    start=20,
                ):
                    other = actions_events.capture_sql_event(
                        **{
                            "repo": event.repo,
                            "event_name": "merge_group",
                            "action": "checks_requested",
                            "origin_op": f"queue:{pk}",
                            "occurrence": occurrence,
                            "ref": event.ref,
                            "peeled_commit": event.peeled_commit,
                            "force_capture": True,
                            **event_fields,
                        }
                    )
                    with (
                        self.subTest(matching_event=change),
                        self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"),
                        transaction.atomic(),
                    ):
                        MergeCandidate.objects.create(attempt_id=pk, event=other, **{**fields, **change})
                # Only a queued attempt gets a candidate: a waiting immediate copy is refused.
                for queued in (False, True):
                    with self.subTest(queued=queued), transaction.atomic():
                        original = attempt.get()
                        attempt.update(status="cancelled", reason="Cancelled.")
                        copy = MergeAttempt.objects.create(
                            **{
                                f.attname: getattr(original, f.attname)
                                for f in MergeAttempt._meta.concrete_fields
                                if f.attname not in ("id", "status", "reason", "queued")
                            },
                            queued=queued,
                        )
                        own = actions_events.capture_sql_event(
                            event.repo,
                            "merge_group",
                            "checks_requested",
                            f"queue:{copy.pk}",
                            ref=event.ref,
                            peeled_commit=event.peeled_commit,
                            force_capture=True,
                        )
                        if queued:
                            MergeCandidate.objects.create(attempt_id=copy.pk, event=own, **fields)
                        else:
                            with (
                                self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"),
                                transaction.atomic(),
                            ):
                                MergeCandidate.objects.create(attempt_id=copy.pk, event=own, **fields)
                        transaction.set_rollback(True)
                ActionRequirements.objects.filter(policy__repo=self.repo_row).update(queue=False)
                with self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"), transaction.atomic():
                    MergeCandidate.objects.create(attempt_id=pk, event=event, **fields)
                ActionRequirements.objects.filter(policy__repo=self.repo_row).update(queue=True)
                MergeCandidate.objects.create(attempt_id=pk, event=event, **fields)
                # The attempt must still be waiting.
                MergeCandidate.objects.filter(pk=pk).delete()
                attempt.update(status="cancelled", reason="Cancelled.")
                with self.assertRaisesMessage(IntegrityError, "merge_candidate_insert"), transaction.atomic():
                    MergeCandidate.objects.create(attempt_id=pk, event=event, **fields)
                transaction.set_rollback(True)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(
                    "CREATE TRIGGER merge_candidate_keep BEFORE DELETE ON hosting_mergecandidate WHEN 1 "
                    "BEGIN SELECT RAISE(ABORT,'merge_candidate_keep'); END"
                )

    def test_requirements_need_a_queue_only_rule_for_queue_checks(self):
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        ActionRequirements.objects.filter(pk=rule.pk).update(queue=False)
        MergePolicy.objects.filter(pk=rule.pk).update(queue_only=False)
        with self.assertRaisesMessage(IntegrityError, "actions_requirements_queue_update"), transaction.atomic():
            ActionRequirements.objects.filter(pk=rule.pk).update(queue=True)
        ActionRequirements.objects.filter(pk=rule.pk).delete()
        with self.assertRaisesMessage(IntegrityError, "actions_requirements_queue_insert"), transaction.atomic():
            ActionRequirements.objects.create(policy=rule, jobs=[{"path": PATH, "job": "test"}], queue=True)


class MergeGroupFilterTests(QueueCase):
    def checkout_view(self, pk, branch):
        """The scoped checkout view of the candidate's merge_group job while `branch` also exists."""
        self.process()
        job = self.queue_run(pk).attempts.get().jobs.first()
        git(self.bare, "update-ref", branch, self.main())
        with tempfile.TemporaryDirectory(prefix="queue-view-") as tmp:
            _build_scoped_bare_view(self.repo_row, SimpleNamespace(job=job), Path(tmp))
            refs = {
                str(path.relative_to(tmp)): path.read_text().strip()
                for path in Path(tmp, "refs").rglob("*")
                if path.is_file()
            }
        return refs

    def test_the_checkout_view_names_the_candidate_despite_branches_of_that_name(self):
        pk = self.enqueue()
        self.operate(limit=1)
        candidate = self.candidate(pk)
        for branch in ("refs/heads/gh-readonly-queue/main", candidate.logical_ref):
            with self.subTest(branch=branch):
                refs = self.checkout_view(pk, branch)
                self.assertEqual(refs[candidate.logical_ref], candidate.candidate_oid)
                self.assertNotIn("refs/heads/gh-readonly-queue/main", refs)
                self.assertEqual(refs["refs/heads/main"], self.main())
                git(self.bare, "update-ref", "-d", branch)

    def test_filters_match_the_base_branch_and_activity_type(self):
        logical = "refs/heads/gh-readonly-queue/main/pr-1-" + "a" * 40
        info = {"base_ref": "refs/heads/main"}
        for cfg, matched in (
            ({}, True),
            ({"branches": ["main"]}, True),
            ({"branches": ["gh-readonly-queue/**"]}, False),
            ({"branches": ["release"]}, False),
            ({"branches_ignore": ["main"]}, False),
            ({"branches_ignore": ["release"]}, True),
            ({"types": ["checks_requested"]}, True),
            ({"types": ["destroyed"]}, False),
        ):
            with self.subTest(cfg=cfg):
                self.assertEqual(
                    actions_events.evaluate_trigger_filters(
                        "merge_group", "checks_requested", logical, [], cfg, diff_info=info
                    )[0],
                    matched,
                )

    def test_the_merge_command_sweeps_only_refs_of_ended_candidates(self):
        pk = self.enqueue()
        self.operate(limit=1)
        git(self.bare, "update-ref", "refs/git-platform/queue/999999", self.head)
        with locked(Repository.objects.get(pk=self.repo_row.pk)) as work:
            merges.reconcile(work)
        self.assertEqual(
            self.private_refs(), f"refs/git-platform/queue/{pk} {self.candidate(pk).candidate_oid}"
        )
