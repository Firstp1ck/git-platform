"""M8a: Actions jobs required by a protected branch rule, through one predicate."""

import itertools
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.db import IntegrityError, connection, transaction
from django.test import override_settings

from hosting.actions import events as actions_events
from hosting.actions import graph, requirements, validator
from hosting.models import (
    ActionEvent,
    ActionJob,
    ActionRequirements,
    ActionRun,
    MergeAttempt,
    MergePolicy,
    Pull,
    Repository,
)
from hosting.publication import Publication, locked

from . import test_actions_m5 as m5
from . import test_actions_m5_reruns as reruns
from .base import git
from .test_landing import LandingCase
from .test_reviews import key

PATH = ".github/workflows/ci.yml"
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
  lint:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - run: echo lint
  gated:
    if: false
    runs-on: ubuntu-latest
    steps:
      - run: echo gated
"""


class RequiredJobsCase(m5.M5Helpers, LandingCase):
    rerun = reruns.ActionsM5RerunTests.rerun

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({PATH: WORKFLOW}, "add ci")
        self.policy = self.approve(PATH, self.commit)
        _pool, self.token = self.enroll()
        self.scopes = (f"m8-{n}" for n in itertools.count())
        self.events = itertools.count()
        self.write(
            self.policy_url,
            branch="main",
            version="0",
            protected="true",
            approvals="0",
            checks="",
            queue_only="false",
        )
        self.version = self.owner.get(self.required_url, {"branch": "main"}).json()["version"]

    @property
    def required_url(self):
        return self.actions_url + "/required_jobs"

    def require(self, jobs, version=None, client=None, queue="false"):
        return self.post(
            client or self.owner,
            self.required_url,
            request_id=key(),
            branch="main",
            version=str(self.version if version is None else version),
            jobs=jobs,
            queue=queue,
        )

    def require_ok(self, jobs, queue="false"):
        resp = self.require(jobs, queue=queue)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.version = resp.json()["version"]
        return resp.json()

    def items(self, client=None):
        resp = (client or self.member).get(self.detail + "/required_jobs")
        self.assertEqual(resp.status_code, 200, resp.content)
        return [(i["job"], i["status"], i["reason"]) for i in resp.json()["items"]]

    def blockers(self):
        return self.review()["blockers"]

    def revision(self):
        revision = self.member.get(self.detail + "/required_jobs").json()["revision"]
        return {"base_oid": revision["base_oid"], "head_oid": revision["head_oid"]}

    def event(self, number=1):
        """Record a pull_request event for the current pair and admit its run, as a push to the head would."""
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            actions_events.capture_sql_event(
                Repository.objects.get(pk=self.repo_row.pk),
                "pull_request",
                "synchronize",
                f"m8:{next(self.events)}",
                actor=User.objects.get(username="alex"),
                ref="refs/heads/main",
                pull_number=number,
                pull_generation=1,
            )
        with self.captureOnCommitCallbacks(execute=True):
            actions_events.process_events(repo=self.repo_row)
        return ActionRun.objects.filter(repo=self.repo_row, event_name="pull_request").order_by("-number").first()

    def run_jobs(self, exit_codes=None, limit=None):
        """Drive claimable jobs; `exit_codes` maps job IDs (or `job:name=value` for one matrix cell) to exit codes."""
        exit_codes = exit_codes or {}
        done = 0
        while limit is None or done < limit:
            with self.captureOnCommitCallbacks(execute=True):
                claimed = self.poll(self.token, scope := next(self.scopes))
                if claimed is None:
                    return done
                plan = claimed["plan"]
                cell = ",".join(f"{name}={value}" for name, value in sorted((plan.get("matrix") or {}).items()))
                code = exit_codes.get(f"{plan['job_id']}:{cell}", exit_codes.get(plan["job_id"], 0))
                self.drive(self.token, claimed, scope, exit_code=code)
            done += 1
        return done

    def push_head(self):
        git(self.work, "fetch", "origin", "fix/http")
        git(self.work, "checkout", "-B", "fix/http", "FETCH_HEAD")
        (self.work / "notes.txt").write_text("first\nafter again\nlast\n")
        git(self.work, "commit", "-am", "head change")
        git(self.work, "push", "origin", "HEAD:refs/heads/fix/http")
        git(self.work, "checkout", "main")


class RequiredJobsTests(RequiredJobsCase):
    def test_every_matrix_cell_must_succeed_for_the_current_pair(self):
        self.require_ok(f"{PATH}:test")
        self.assertIn("checks_required", self.blockers())
        self.assertEqual(self.items(), [("test", "missing", "no_run_for_revision")])

        self.event()
        self.assertEqual(self.items()[0][1], "pending")
        self.run_jobs({"lint": 0}, limit=1)
        self.assertIn("checks_required", self.blockers())
        self.run_jobs()
        self.assertEqual(self.items(), [("test", "success", "")])
        self.assertEqual(self.blockers(), [])
        detail = self.member.get(self.detail + "/required_jobs").json()["items"][0]
        self.assertEqual([c["status"] for c in detail["cells"]], ["succeeded", "succeeded"])

        # A new head is a new pair: the earlier success no longer counts.
        self.push_head()
        self.assertEqual(self.items(), [("test", "missing", "no_run_for_revision")])
        self.assertIn("checks_required", self.blockers())
        self.event()
        self.assertEqual(self.items()[0][1], "pending")
        self.run_jobs()
        self.assertEqual(self.blockers(), [])

    def test_failures_skips_and_tolerated_failures_block(self):
        self.require_ok(f"{PATH}:gated\n{PATH}:lint\n{PATH}:test")
        self.event()
        self.run_jobs({"lint": 1, "test:n=2": 1})
        items = {job: (status, reason) for job, status, reason in self.items()}
        self.assertEqual(items["lint"], ("failure", "step_failed"))
        self.assertEqual(items["gated"][0], "skipped")
        self.assertEqual(items["test"], ("failure", "step_failed"))
        self.assertIn("checks_required", self.blockers())

    def test_an_unplanned_job_or_unpublished_result_blocks(self):
        self.require_ok(f"{PATH}:test\n{PATH}:nosuch")
        self.event()
        self.run_jobs()
        items = {job: status for job, status, _reason in self.items()}
        self.assertEqual(items, {"nosuch": "missing", "test": "success"})
        self.assertIn("checks_required", self.blockers())
        self.require_ok(f"{PATH}:test")
        self.assertEqual(self.blockers(), [])
        # A result stored while the job's authority had lapsed is not published, and proves nothing.
        ActionJob.objects.filter(job_id="test", matrix_key__contains='"n":2').update(published_at=None)
        self.assertEqual(self.items(), [("test", "failure", "unverified")])
        self.assertIn("checks_required", self.blockers())

    def test_a_moved_base_needs_a_new_run(self):
        self.require_ok(f"{PATH}:test")
        self.event()
        self.run_jobs()
        self.assertEqual(self.blockers(), [])
        self.commit_files({"base.txt": "moved\n"}, "move base")
        self.assertEqual(self.items(), [("test", "missing", "no_run_for_revision")])
        self.assertIn("checks_required", self.blockers())

    def test_runs_of_another_pull_or_generation_do_not_count(self):
        self.require_ok(f"{PATH}:test")
        self.event()
        self.run_jobs()
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        revision = self.revision()
        # Events are immutable, so the same evidence is asked for on behalf of another pull and
        # a later generation of this one.
        for number, generation, status in ((1, 1, "success"), (2, 1, "missing"), (1, 2, "missing")):
            pull = SimpleNamespace(number=number, lifecycle=SimpleNamespace(generation=generation))
            with self.subTest(number=number, generation=generation):
                self.assertEqual([i["status"] for i in requirements.checks(rule, pull, revision)], [status])

    def test_no_comparison_means_no_evidence(self):
        self.require_ok(f"{PATH}:test")
        self.event()
        self.run_jobs()
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        pull = Pull.objects.select_related("lifecycle").get(repo=self.repo_row, number=1)
        items = requirements.checks(rule, pull, None)
        self.assertEqual([(i["status"], i["reason"]) for i in items], [("missing", "comparison_unavailable")])
        self.assertFalse(requirements.satisfied(rule, pull, None))

    def test_manual_reports_cannot_stand_in_for_a_job(self):
        self.require_ok(f"{PATH}:test")
        # Manual names cannot hold a path, so the closest spellings stand in.
        for name in ("test", "ci", "ci-test"):
            self.write(self.detail + "/checks", generation="1", **self.revision(), status="success", name=name)
        self.assertEqual(self.items(), [("test", "missing", "no_run_for_revision")])
        self.assertIn("checks_required", self.blockers())

    def test_a_rerun_supersedes_the_failed_attempt(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs({"test": 1})
        self.assertEqual(self.items()[0][1], "failure")
        attempt = run.attempts.get()
        resp = self.rerun(attempt)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.items()[0][1], "pending")
        self.run_jobs()
        detail = self.member.get(self.detail + "/required_jobs").json()["items"][0]
        self.assertEqual((detail["status"], detail["attempt_number"]), ("success", 2))
        self.assertEqual(self.blockers(), [])

    def test_the_newest_run_for_the_pair_decides(self):
        self.require_ok(f"{PATH}:test")
        self.event()
        self.run_jobs()
        self.assertEqual(self.blockers(), [])
        newer = self.event()
        self.assertEqual(
            self.member.get(self.detail + "/required_jobs").json()["items"][0]["run_id"], newer.pk
        )
        self.assertIn("checks_required", self.blockers())

    def test_a_changed_or_disabled_policy_blocks(self):
        self.require_ok(f"{PATH}:test")
        self.event()
        self.run_jobs()
        self.assertEqual(self.blockers(), [])
        resp = self.post(self.owner, f"{self.actions_url}/{self.policy['id']}/disable", request_id=key())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.items(), [("test", "disabled", "workflow_disabled")])
        self.approve(PATH, self.commit, version=2)
        self.assertEqual(self.items(), [("test", "stale", "policy_changed")])
        self.assertIn("checks_required", self.blockers())

    def test_requirements_hold_while_execution_is_disabled(self):
        self.require_ok(f"{PATH}:test")
        with override_settings(ACTIONS_ENABLED=False):
            run = self.event()
            self.assertEqual(run.attempts.get().status, "pending")
            self.assertEqual(self.items()[0][1], "pending")
            self.assertIn("checks_required", self.blockers())

    def test_merging_rechecks_the_requirement(self):
        self.require_ok(f"{PATH}:test")
        self.error(
            self.post(self.owner, self.detail + "/merge", method="merge", request_id=key(), generation="1", **self.revision()),
            409,
            "merge_blocked",
        )
        self.event()
        self.run_jobs()
        resp = self.post(self.owner, self.detail + "/merge", method="merge", request_id=key(), generation="1", **self.revision())
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_a_pin_for_another_pair_does_not_relabel_a_run(self):
        # Two processors can resolve one event around a head move: the loser leaves a pin for the
        # new pair on the event whose run tested the old pair.
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        event = ActionEvent.objects.get(pk=int(run.event_key.removeprefix("event:")))
        self.push_head()
        with locked(Repository.objects.get(pk=self.repo_row.pk)) as work:
            resolved = actions_events._resolve_event_source(work, event)
        self.assertTrue(resolved["ok"])
        self.assertNotEqual(resolved["source_commit"], run.source_commit)
        self.assertEqual(self.items(), [("test", "missing", "no_run_for_revision")])
        self.assertIn("checks_required", self.blockers())
        self.error(
            self.post(self.owner, self.detail + "/merge", method="merge", request_id=key(), generation="1", **self.revision()),
            409,
            "merge_blocked",
        )

    def test_a_partial_rerun_blocks_until_it_finishes(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        self.assertEqual(self.blockers(), [])
        self.assertEqual(self.rerun(run.attempts.get(), jobs=["lint"]).status_code, 200)
        # The new attempt starts with copies of the successful test cells.
        self.assertEqual(self.items(), [("test", "pending", "waiting_for_jobs")])
        self.assertIn("checks_required", self.blockers())
        self.run_jobs()
        self.assertEqual(self.items(), [("test", "success", "")])
        self.assertEqual(self.blockers(), [])

    def test_a_cancelled_partial_rerun_blocks(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        self.assertEqual(self.rerun(run.attempts.get(), jobs=["lint"]).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.post(self.owner, f"{self.actions_url}/runs/{run.pk}/cancel", request_id=key())
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(run.attempts.order_by("-attempt_number").first().status, "cancelled")
        self.assertEqual(self.items(), [("test", "cancelled", "attempt_cancelled")])
        self.assertIn("checks_required", self.blockers())

    def test_an_attempt_left_for_recovery_blocks(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        latest = run.attempts.get()
        policy = requirements._latest_policy(self.repo_row, PATH)
        self.assertEqual(requirements._verdict(latest, policy, "test")[:2], ("success", ""))
        # Status guards keep a finished attempt from moving back, so the verdict is asked directly.
        for status, verdict in (
            ("recovery_required", "failure"),
            ("invalidated", "failure"),
            ("rejected", "failure"),
            ("cancelled", "cancelled"),
            ("cancelling", "pending"),
            ("pending", "pending"),
        ):
            latest.status = status
            with self.subTest(status=status):
                self.assertEqual(requirements._verdict(latest, policy, "test")[0], verdict)

    def test_copies_of_cells_from_an_older_policy_are_stale(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        self.approve(PATH, self.commit, version=1)
        self.assertEqual(self.items(), [("test", "stale", "policy_changed")])
        self.assertEqual(self.rerun(run.attempts.get(), jobs=["lint"]).status_code, 200)
        self.run_jobs()
        latest = run.attempts.order_by("-attempt_number").first()
        self.assertEqual(latest.status, "succeeded")
        self.assertNotEqual(latest.policy_id, run.attempts.get(attempt_number=1).policy_id)
        self.assertEqual(self.items(), [("test", "stale", "policy_changed")])
        self.assertIn("checks_required", self.blockers())

    def test_the_final_check_sees_evidence_change_after_preparation(self):
        self.require_ok(f"{PATH}:test")
        run = self.event()
        self.run_jobs()
        first = run.attempts.get()
        prepare = Publication.prepare

        def prepare_then_rerun(work, attempt, revision):
            prepare(work, attempt, revision)
            self.assertEqual(self.rerun(first).status_code, 200)

        with patch.object(Publication, "prepare", prepare_then_rerun):
            resp = self.post(
                self.owner, self.detail + "/merge", method="merge", request_id=key(), generation="1", **self.revision()
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(MergeAttempt.objects.get(pk=resp.json()["id"]).status, "blocked")


class RequiredJobsApiTests(RequiredJobsCase):
    def setUp(self):
        super().setUp()
        push = self.commit_files({".github/workflows/push.yml": WORKFLOW.replace("  pull_request:", "  push:")}, "push")
        self.approve(".github/workflows/push.yml", push)

    def test_administrators_replace_the_list_under_the_rule_version(self):
        self.version_before = self.version
        self.assertEqual(
            self.owner.get(self.required_url, {"branch": "main"}).json(),
            {"branch": "main", "version": self.version, "jobs": [], "queue": False},
        )
        saved = self.require_ok(f"{PATH}:test\n{PATH}:lint")
        self.assertEqual(saved["jobs"], [{"path": PATH, "job": "lint"}, {"path": PATH, "job": "test"}])
        self.assertEqual(saved["version"], self.version_before + 1)
        # The rule's version advanced, so an editor holding the old version is refused.
        self.error(self.require(f"{PATH}:test", version=saved["version"] - 1), 409, "policy_changed")
        self.error(
            self.post(
                self.owner,
                self.policy_url,
                request_id=key(),
                branch="main",
                version=str(saved["version"] - 1),
                protected="false",
                approvals="0",
                checks="",
                queue_only="false",
            ),
            409,
            "policy_changed",
        )
        self.error(
            self.post(
                self.owner,
                self.policy_url,
                request_id=key(),
                branch="main",
                version=str(self.version),
                protected="false",
                approvals="0",
                checks="",
                queue_only="false",
            ),
            409,
            "requirements_present",
        )
        line = "Each line must be a workflow path, a colon and a job ID."
        for jobs, detail in (
            ("test", line),
            (f"{PATH}:", line),
            (f"{PATH}:1bad", line),
            (f"{PATH}:a b", line),
            ("workflows/ci.yml:test", line),
            (".github/workflows/missing.yml:test", "has no enabled policy that runs on pull_request"),
            (".github/workflows/push.yml:test", "has no enabled policy that runs on pull_request"),
            (f"{PATH}:test\n{PATH}:test", "distinct jobs"),
            ("\n".join(f"{PATH}:j{n}" for n in range(17)), "distinct jobs"),
        ):
            with self.subTest(jobs=jobs):
                resp = self.require(jobs)
                self.error(resp, 400, "invalid_input")
                self.assertIn(detail, resp.json()["detail"])
        resp = self.post(
            self.owner,
            self.required_url,
            request_id=key(),
            branch="fix/http",
            version="0",
            jobs=f"{PATH}:test",
            queue="false",
        )
        self.error(resp, 400, "invalid_input")
        self.assertIn("Only a protected branch", resp.json()["detail"])
        self.error(self.require(f"{PATH}:test", client=self.member), 403, "forbidden")
        cleared = self.require_ok("")
        self.assertEqual(cleared["jobs"], [])
        self.assertFalse(ActionRequirements.objects.exists())

    def test_only_members_read_the_details(self):
        self.require_ok(f"{PATH}:test")
        self.post(self.owner, self.url + "/visibility", request_id=key(), visibility="public")
        Repository.objects.filter(pk=self.repo_row.pk).update(visibility="public")
        resp = self.client.get(self.detail + "/required_jobs")
        self.assertIn(resp.status_code, (401, 403, 404), resp.content)

    def test_the_copied_constants_match_their_sources(self):
        self.assertEqual(requirements.WORKFLOW_PATH.pattern, validator.WORKFLOW_PATH.pattern)
        self.assertEqual(requirements.MAX_JOB_KEY, graph.MAX_JOB_KEY)

    def test_sql_guards_hold_without_the_application(self):
        rule = MergePolicy.objects.get(repo=self.repo_row, branch="main")
        good = [{"path": PATH, "job": "test"}]
        for jobs in (
            [],
            [{"path": PATH}],
            [{"path": PATH, "job": "test", "x": 1}],
            [{"path": PATH, "job": "a b"}],
            [{"path": ".github/workflows/missing.yml", "job": "test"}],
            [{"path": PATH, "job": 123}],
            [{"path": PATH, "job": "j" * 129}],
            *([{"path": PATH, "job": job}] for job in ("1bad", "-bad", "/test", "test/", "call//inner", "call/1x", "call/-x")),
            good + good,
            "test",
        ):
            with self.subTest(jobs=jobs), self.assertRaises(IntegrityError), transaction.atomic():
                ActionRequirements.objects.create(policy=rule, jobs=jobs)
        ActionRequirements.objects.create(policy=rule, jobs=good)
        elsewhere = Repository.objects.create(owner=self.repo_row.owner, name="elsewhere")
        for change in ({"protected": False, "approvals": 0}, {"branch": "other"}, {"repo_id": elsewhere.pk}):
            with self.subTest(change=change), self.assertRaises(IntegrityError), transaction.atomic():
                MergePolicy.objects.filter(pk=rule.pk).update(**change)
        replace = (
            "INSERT OR REPLACE INTO hosting_mergepolicy(id,repo_id,branch,version,protected,approvals,checks,queue_only)"
            " VALUES(%s,%s,%s,99,1,0,'[]',0)"
        )
        # REPLACE removes a conflicting row without firing delete triggers: either the same ID or
        # the same branch would swap the rule out.
        for pk, branch in ((rule.pk, "other"), (rule.pk + 1000, "main")):
            with (
                self.subTest(pk=pk, branch=branch),
                self.assertRaisesMessage(IntegrityError, "actions_policy_replace"),
                transaction.atomic(),
                connection.cursor() as cursor,
            ):
                cursor.execute(replace, [pk, self.repo_row.pk, branch])
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionRequirements.objects.filter(pk=rule.pk).update(jobs=[])
        unprotected = MergePolicy.objects.create(repo=self.repo_row, branch="dev")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionRequirements.objects.create(policy=unprotected, jobs=good)
