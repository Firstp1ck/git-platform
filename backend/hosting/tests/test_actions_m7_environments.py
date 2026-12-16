"""M7b: protected environments, their API, and the gate a job waits behind before a runner."""

import io
import itertools
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from hosting.actions import concurrency, environments, graph
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionAttempt,
    ActionEnvironment,
    ActionEnvironmentGate,
    ActionEnvironmentSnapshot,
    ActionEnvironmentVariable,
    ActionJob,
    ActionSettingsClock,
    Audit,
    Grant,
    MergePolicy,
    Receipt,
    Repository,
)

from . import test_actions_m5 as m5
from . import test_actions_m5_reruns as reruns
from .base import client_for
from .test_landing import LandingCase
from .test_reviews import key

WORKFLOW_PATH = ".github/workflows/deploy.yml"
WORKFLOW = """name: Deploy
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  deploy:
    needs: build
    environment: production
    runs-on: ubuntu-latest
    steps:
      - run: echo deploy
  after:
    needs: deploy
    runs-on: ubuntu-latest
    steps:
      - run: echo after
"""


def add_user(name, role=None):
    with patch("sys.stdin", io.StringIO("local-test\n")):
        call_command("create_user", name, "--password-stdin")
    if role:
        call_command("grant", "lab/relay", name, role)
    return client_for(name)


class EnvironmentApiTests(LandingCase):
    def setUp(self):
        super().setUp()
        self.envs_url = self.url + "/actions/environments"

    def put(self, name, version, client=None, *, reviewers="", wait_timer="0", branch_policy="all", patterns=""):
        return (client or self.owner).post(
            f"{self.envs_url}/{name}",
            json.dumps(
                {
                    "request_id": key(),
                    "version": str(version),
                    "reviewers": reviewers,
                    "wait_timer": wait_timer,
                    "branch_policy": branch_policy,
                    "patterns": patterns,
                }
            ),
            content_type="application/json",
        )

    def remove(self, name, version, client=None):
        return (client or self.owner).post(
            f"{self.envs_url}/{name}/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )

    def test_administrators_write_versioned_rules_that_members_read(self):
        created = self.put("Production", 0, reviewers="alex,lab", wait_timer="30")
        self.assertEqual(created.json(), {"name": "Production", "version": 1})
        # Names compare case-insensitively, as on GitHub.
        self.error(self.put("production", 0), 409, "actions_environment_conflict")
        replaced = self.put(
            "PRODUCTION", 1, branch_policy="selected", patterns="branch:release/*\ntag:v*\nbranch:release/*"
        )
        self.assertEqual(replaced.json(), {"name": "Production", "version": 2})
        self.error(self.put("production", 1), 409, "actions_environment_conflict")

        listed = self.member.get(self.envs_url).json()["items"]
        self.assertEqual(
            [(e["name"], e["version"], e["reviewers"], e["wait_timer"], e["branch_policy"], e["patterns"]) for e in listed],
            [("Production", 2, [], 0, "selected", ["branch:release/*", "tag:v*"])],
        )
        self.assertEqual(self.member.get(f"{self.envs_url}/production").json()["version"], 2)

        # Every environment of the repository draws versions from one clock.
        self.assertEqual(self.put("staging", 0).json()["version"], 3)
        self.error(self.remove("production", 1), 409, "actions_environment_conflict")
        self.assertEqual(self.remove("production", 2).json(), {"name": "Production", "deleted": True})
        self.error(self.member.get(f"{self.envs_url}/production"), 404, "not_found")
        # The delete consumed revision 4, so a recreated environment never reuses an old version.
        self.assertEqual(self.put("Production", 0).json()["version"], 5)

        actions = [a for a in Audit.objects.filter(repo=self.repo_row).order_by("pk").values_list("action", "subject") if "environment" in a[0]]
        self.assertEqual(
            actions,
            [
                ("Create Actions environment", "Production"),
                ("Update Actions environment", "Production"),
                ("Create Actions environment", "staging"),
                ("Delete Actions environment", "Production"),
                ("Create Actions environment", "Production"),
            ],
        )
        self.assertTrue(Receipt.objects.filter(endpoint__startswith=self.envs_url).exists())

    def test_rules_are_checked(self):
        add_user("sam")  # not a member
        for fields in (
            {"reviewers": "sam"},
            {"reviewers": "nobody"},
            {"reviewers": "alex,alex"},
            {"reviewers": ",".join(["lab"] * 7)},
            {"wait_timer": "43201"},
            {"wait_timer": "-1"},
            {"wait_timer": "01"},
            {"branch_policy": "some"},
            {"branch_policy": "selected"},
            {"branch_policy": "all", "patterns": "branch:main"},
            {"branch_policy": "selected", "patterns": "main"},
            {"branch_policy": "selected", "patterns": "branch:[ab]"},
            {"branch_policy": "selected", "patterns": "branch:a\\b"},
            {"branch_policy": "selected", "patterns": "\n".join(f"branch:b{n}" for n in range(51))},
        ):
            with self.subTest(fields=fields):
                self.error(self.put("prod", 0, **fields), 400, "invalid_input")
        for name in ("...", "."):
            self.error(self.put(name, 0), 400, "invalid_input")
        for name in ("has space", "a" * 256, "sl/ash"):
            self.assertEqual(self.put(name.replace(" ", "%20"), 0).status_code, 404)
        self.assertEqual(self.put("a" * 255, 0, wait_timer="43200").status_code, 200)
        self.assertEqual(self.put("v1.2_x-y", 0, reviewers="lab").status_code, 200)

    def test_only_administrators_write_and_only_members_read(self):
        self.assertEqual(self.put("prod", 0).status_code, 200)
        self.assertEqual(self.member.get(self.envs_url).status_code, 200)
        self.error(self.put("prod", 1, client=self.member), 403, "forbidden")
        self.error(self.remove("prod", 1, client=self.member), 403, "forbidden")
        visitor = add_user("sam")
        self.assertEqual(visitor.get(self.envs_url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.envs_url).status_code, 401)

    def test_a_repository_holds_at_most_100_environments(self):
        for n in range(100):
            self.assertEqual(self.put(f"e{n}", 0).status_code, 200)
        self.error(self.put("one-more", 0), 409, "actions_environment_limit")

    def test_branch_policies_match_githubs_patterns(self):
        def env(policy, *patterns):
            return SimpleNamespace(branch_policy=policy, patterns=list(patterns))

        repo = self.repo_row
        self.assertTrue(environments.admits(env("all"), repo, ""))
        # A dispatched run has no ref, so any restriction refuses it.
        self.assertFalse(environments.admits(env("selected", "branch:**"), repo, ""))
        self.assertFalse(environments.admits(env("protected"), repo, "refs/heads/main"))
        MergePolicy.objects.create(repo=repo, branch="main", version=1, protected=True)
        self.assertTrue(environments.admits(env("protected"), repo, "refs/heads/main"))
        self.assertFalse(environments.admits(env("protected"), repo, "refs/tags/main"))
        self.assertFalse(environments.admits(env("protected"), repo, "refs/pull/1/merge"))
        selected = env("selected", "branch:release/*", "branch:hot**", "tag:v?.*")
        for ref, admitted in (
            ("refs/heads/release/v1", True),
            ("refs/heads/release/v1/extra", False),
            ("refs/heads/release", False),
            ("refs/heads/hotfix/a/b", True),
            ("refs/heads/v1.0", False),
            ("refs/tags/v1.0", True),
            ("refs/tags/v10.0", False),
            ("refs/tags/release/v1", False),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(environments.admits(selected, repo, ref), admitted)

    def test_sql_guards_hold_the_rules_without_the_application(self):
        now = timezone.now()
        user = self.repo_row.owner
        rules = dict(
            repo=self.repo_row, name="Prod", key="prod", version=1, reviewers=[], wait_minutes=0,
            branch_policy="all", patterns=[], updated_by=user, created_at=now, updated_at=now,
        )

        def insert(**fields):
            with transaction.atomic():
                return ActionEnvironment.objects.create(**{**rules, **fields})

        with self.assertRaises(IntegrityError):
            insert()
        ActionSettingsClock.objects.create(repo=self.repo_row, revision=1)
        for bad in (
            {"key": "Prod"},
            {"name": "a/b", "key": "a/b"},
            {"name": "..", "key": ".."},
            {"name": "", "key": ""},
            {"version": 2},
            {"wait_minutes": 43201},
            {"branch_policy": "selected"},
            {"patterns": ["branch:x"]},
            {"reviewers": [1, 2, 3, 4, 5, 6, 7]},
            {"reviewers": {"a": 1}},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                insert(**bad)
        row = insert()
        with self.assertRaises(IntegrityError):
            insert()
        for bad in ({"version": 1, "wait_minutes": 5}, {"version": 2, "name": "Other"}):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                ActionEnvironment.objects.filter(pk=row.pk).update(**bad)


class EnvironmentRunCase(m5.M5Helpers, LandingCase):
    """Helpers for runs of a workflow whose `deploy` job names an environment."""

    rerun = reruns.ActionsM5RerunTests.rerun
    workflow = WORKFLOW

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({WORKFLOW_PATH: self.workflow}, "add deploy workflow")
        self.policy = self.approve(WORKFLOW_PATH, self.commit)
        _pool, self.token = self.enroll()
        self.scopes = (f"m7-env-{n}" for n in itertools.count())

    def environment(self, version=0, **rules):
        body = {"reviewers": "", "wait_timer": "0", "branch_policy": "all", "patterns": "", **rules}
        resp = self.owner.post(
            f"{self.actions_url}/environments/production",
            json.dumps({"request_id": key(), "version": str(version), **body}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["version"]

    def start(self):
        """Dispatch (as alex), then run `build` so `deploy` reaches its gate."""
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt = ActionAttempt.objects.get(run_id=resp.json()["id"])
        self.run_job("build")
        return attempt

    def run_job(self, job_id):
        with self.captureOnCommitCallbacks(execute=True):
            job = self.poll(self.token, scope := next(self.scopes))
            self.assertIsNotNone(job, f"{job_id} was not claimable")
            self.assertEqual(job["plan"]["job_id"], job_id)
            self.drive(self.token, job, scope)

    def nothing_claimable(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.assertIsNone(self.poll(self.token, next(self.scopes)))

    def job(self, attempt, job_id="deploy"):
        return ActionJob.objects.get(attempt=attempt, job_id=job_id)

    def pending_url(self, attempt):
        return f"{self.actions_url}/runs/{attempt.run_id}/pending_deployments"

    def listed_gates(self, attempt, environments_="production"):
        names = {n.lower() for n in environments_.split(",")}
        items = self.owner.get(self.pending_url(attempt)).json()["items"]
        return ",".join(str(i["id"]) for i in items if i["environment"].lower() in names)

    def decide(self, attempt, client, state="approved", environments_="production", comment="ok", gates=None):
        """Decide as a client would: list the pending deployments, then send back their IDs."""
        body = {
            "request_id": key(),
            "environments": environments_,
            "gates": self.listed_gates(attempt, environments_) if gates is None else gates,
            "state": state,
            "comment": comment,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(self.pending_url(attempt), json.dumps(body), content_type="application/json")


class EnvironmentRunTests(EnvironmentRunCase):
    def test_an_unknown_environment_fails_the_job(self):
        attempt = self.start()
        self.assertEqual((self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_unknown"))
        self.assertEqual(self.job(attempt, "after").status, "skipped")
        self.nothing_claimable()

    def test_a_reviewer_who_did_not_start_the_run_approves_it(self):
        self.environment(reviewers="alex,lab")
        attempt = self.start()
        deploy = self.job(attempt)
        self.assertEqual((deploy.status, deploy.reason), ("waiting", "environment_pending"))
        self.assertIn('"environment": "production"', json.dumps(deploy.plan))
        self.nothing_claimable()

        # alex dispatched the run, so only lab may approve it.
        listed = self.member.get(self.pending_url(attempt)).json()
        self.assertEqual(
            [(i["environment"], i["job_id"], i["current_user_can_approve"]) for i in listed["items"]],
            [("production", "deploy", False)],
        )
        self.assertTrue(self.owner.get(self.pending_url(attempt)).json()["items"][0]["current_user_can_approve"])
        self.error(self.decide(attempt, self.member), 403, "actions_self_review")
        self.error(self.decide(attempt, self.owner, environments_="staging", gates="1"), 404, "not_found")
        self.error(self.decide(attempt, self.owner, state="maybe"), 400, "invalid_input")
        for gates in ("", "x", "01", "1,1"):
            with self.subTest(gates=gates):
                self.error(self.decide(attempt, self.owner, gates=gates), 400, "invalid_input")
        gate_id = ActionEnvironmentGate.objects.get().pk
        self.error(self.decide(attempt, self.owner, gates=str(gate_id + 1)), 409, "actions_deployments_changed")
        self.error(
            self.decide(attempt, self.owner, gates=f"{gate_id},{gate_id + 1}"), 409, "actions_deployments_changed"
        )

        decided = self.decide(attempt, self.owner)
        self.assertEqual(decided.status_code, 200, decided.content)
        self.assertEqual(
            decided.json()["items"],
            [{"id": gate_id, "environment": "production", "job_id": "deploy", "matrix_key": "", "status": "approved"}],
        )
        gate = ActionEnvironmentGate.objects.get(job__attempt=attempt)
        self.assertEqual((gate.status, gate.decided_by.username, gate.comment), ("approved", "lab", "ok"))
        # A second decision finds nothing pending.
        self.error(self.decide(attempt, self.owner, gates=str(gate_id)), 409, "actions_environment_not_pending")
        # The approval restarts the run's deadline and the job's capacity wait.
        self.assertEqual(concurrency.run_started_at(attempt), gate.decided_at)
        self.assertEqual(graph.capacity_wait_started_at(self.job(attempt)), gate.decided_at)

        self.run_job("deploy")
        self.run_job("after")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "succeeded")
        self.assertTrue(Audit.objects.filter(action="Approve Actions deployment", subject=f"production run {attempt.run_id}").exists())

    def test_a_decision_prepared_for_one_attempt_never_lands_on_a_rerun(self):
        self.environment(reviewers="lab")
        first = self.start()
        prepared = self.listed_gates(first)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.member.post(
                f"{self.actions_url}/runs/{first.run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.rerun(first, client=self.member).status_code, 200)
        second = ActionAttempt.objects.filter(run_id=first.run_id).order_by("-attempt_number").first()
        self.run_job("build")
        # The request listed attempt 1's gate; attempt 2's gate stays pending.
        self.error(self.decide(first, self.owner, gates=prepared), 409, "actions_deployments_changed")
        gate = ActionEnvironmentGate.objects.get(job__attempt=second)
        self.assertEqual(gate.status, "pending")
        self.assertEqual(environments.recheck(self.job(second), timezone.now()), environments.INVALIDATED)

    def test_an_approval_after_expiry_expires_the_gate_instead(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        gate = ActionEnvironmentGate.objects.get()
        self.assertTrue(self.owner.get(self.pending_url(attempt)).json()["items"][0]["current_user_can_approve"])
        gates = self.listed_gates(attempt)
        with patch("hosting.actions.environments.timezone.now", return_value=gate.expires_at):
            self.assertFalse(self.owner.get(self.pending_url(attempt)).json()["items"][0]["current_user_can_approve"])
            resp = self.decide(attempt, self.owner, gates=gates)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(resp.json()["items"][0]["status"], "expired")
        gate.refresh_from_db()
        self.assertEqual((gate.status, gate.decided_by_id), ("expired", None))
        self.assertEqual((self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_expired"))
        self.assertFalse(Audit.objects.filter(action="Approve Actions deployment").exists())

    def test_sql_refuses_a_decision_outside_the_gate_lifetime(self):
        self.environment(reviewers="lab")
        self.start()
        gate = ActionEnvironmentGate.objects.get()
        lab = self.repo_row.owner
        for moment in (gate.expires_at, gate.expires_at + timedelta(days=1), gate.created_at - timedelta(seconds=1)):
            with self.subTest(moment=moment), self.assertRaises(IntegrityError), transaction.atomic():
                ActionEnvironmentGate.objects.filter(pk=gate.pk).update(
                    status="approved", decided_by=lab, decided_at=moment
                )
        with transaction.atomic():
            ActionEnvironmentGate.objects.filter(pk=gate.pk).update(
                status="approved", decided_by=lab, decided_at=gate.expires_at - timedelta(seconds=1)
            )


    def test_a_rejection_fails_the_job(self):
        # A grant change cancels running jobs, so the reader joins before the run starts.
        sam = add_user("sam", "reader")
        self.environment(reviewers="lab")
        attempt = self.start()
        self.error(self.decide(attempt, sam), 403, "forbidden")
        rejected = self.decide(attempt, self.owner, state="rejected")
        self.assertEqual(rejected.status_code, 200, rejected.content)
        self.assertEqual((self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_rejected"))
        self.assertEqual(self.job(attempt, "after").status, "skipped")
        self.assertEqual(ActionEnvironmentGate.objects.get().status, "rejected")

    def test_changing_the_environment_fails_waiting_jobs(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.environment(version, reviewers="lab", wait_timer="1")
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )
        self.assertEqual(ActionEnvironmentGate.objects.get().status, "invalidated")
        self.assertEqual(self.job(attempt, "after").status, "skipped")

    def test_deleting_the_environment_fails_waiting_jobs(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.owner.post(
                f"{self.actions_url}/environments/production/delete",
                json.dumps({"request_id": key(), "version": str(version)}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )
        self.assertEqual(ActionEnvironmentGate.objects.get().status, "invalidated")
        self.assertEqual(self.job(attempt, "after").status, "skipped")

    def test_the_permit_rechecks_the_approval(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        claimed = self.poll(self.token, next(self.scopes))
        self.assertEqual(claimed["plan"]["job_id"], "deploy")
        # The rules change after the claim but before the launch permit.
        self.environment(version, reviewers="lab,alex")
        cid = claimed["claim_id"]
        with self.captureOnCommitCallbacks(execute=True):
            permit = self.sup_post(self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"})
        self.error(permit, 409, "actions_permit_denied")
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )
        self.assertEqual(self.job(attempt).claims.get().status, "cancelled")
        self.assertEqual(self.job(attempt, "after").status, "skipped")

    def test_a_reviewer_who_left_cannot_launch_an_approved_job(self):
        sam = add_user("sam", "reader")
        self.environment(reviewers="lab,sam")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, sam).status_code, 200)
        Grant.objects.filter(user__username="sam").delete()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertIsNone(self.poll(self.token, next(self.scopes)))
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )

    def test_the_wait_timer_holds_the_job(self):
        self.environment(wait_timer="5")
        attempt = self.start()
        self.assertEqual(self.job(attempt).reason, "environment_pending")
        self.nothing_claimable()
        gate = ActionEnvironmentGate.objects.get()
        self.assertEqual((gate.status, gate.needs_review), ("approved", False))
        later = gate.release_at + timedelta(seconds=1)
        with patch("hosting.actions.workers.timezone.now", return_value=later):
            self.run_job("deploy")
        self.assertEqual(graph.capacity_wait_started_at(self.job(attempt)), gate.release_at)

    def test_a_pending_approval_expires_after_30_days(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        gate = ActionEnvironmentGate.objects.get()
        self.assertEqual(gate.expires_at - gate.created_at, timedelta(days=30))
        self.assertEqual(environments.expire(now=gate.expires_at - timedelta(seconds=1)), [])
        with self.captureOnCommitCallbacks(execute=True):
            summary = actions_workers.reconcile(repo=self.repo_row)
        self.assertEqual(summary["environment_gates"], 0)
        with patch("hosting.actions.workers.timezone.now", return_value=gate.expires_at), self.captureOnCommitCallbacks(execute=True):
            summary = actions_workers.reconcile(repo=self.repo_row)
        self.assertEqual(summary["environment_gates"], 1)
        self.assertEqual((self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_expired"))
        self.assertEqual(ActionEnvironmentGate.objects.get().status, "expired")
        self.assertEqual(self.job(attempt, "after").status, "skipped")

    def test_a_pending_job_is_not_timed_out_for_capacity(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        later = timezone.now() + timedelta(hours=3)
        with patch("hosting.actions.workers.timezone.now", return_value=later), self.captureOnCommitCallbacks(execute=True):
            actions_workers.reconcile(repo=self.repo_row)
            self.assertIsNone(self.poll(self.token, next(self.scopes)))
        self.assertEqual(self.job(attempt).status, "waiting")

    def test_a_dispatched_run_meets_only_unrestricted_environments(self):
        self.environment(branch_policy="selected", patterns="branch:main")
        attempt = self.start()
        self.assertEqual((self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_branch_denied"))
        self.assertFalse(ActionEnvironmentGate.objects.exists())

    def test_cancelling_the_run_ends_the_wait_and_a_rerun_needs_new_approval(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.member.post(
                f"{self.actions_url}/runs/{attempt.run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.job(attempt).status, "cancelled")
        self.assertEqual(self.owner.get(self.pending_url(attempt)).json()["items"], [])
        gate_id = ActionEnvironmentGate.objects.get(job__attempt=attempt).pk
        self.error(self.decide(attempt, self.owner, gates=str(gate_id)), 409, "actions_environment_not_pending")

        # alex starts the rerun too, so lab may still review it.
        resp = self.rerun(attempt, client=self.member)
        self.assertEqual(resp.status_code, 200, resp.content)
        second = ActionAttempt.objects.filter(run_id=attempt.run_id).order_by("-attempt_number").first()
        self.run_job("build")
        self.assertEqual(ActionEnvironmentGate.objects.get(job__attempt=second).status, "pending")
        approved = self.decide(second, self.owner)
        self.assertEqual(approved.status_code, 200, approved.content)
        self.run_job("deploy")

    def test_gate_guards_hold_without_the_application(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        gate = ActionEnvironmentGate.objects.get()
        alex = self.job(attempt).attempt.actor
        for bad in (
            {"status": "approved"},
            {"status": "approved", "decided_by": alex, "decided_at": timezone.now()},
            {"revision": gate.revision + 1},
            {"digest": "0" * 64},
            {"release_at": gate.release_at + timedelta(days=1)},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                ActionEnvironmentGate.objects.filter(pk=gate.pk).update(**bad)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentGate.objects.filter(pk=gate.pk).delete()
        build = self.job(attempt, "build")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentGate.objects.create(
                job=build, repo=self.repo_row, environment_pk=1, environment_name="production", revision=1,
                needs_review=False, release_at=gate.created_at, expires_at=gate.expires_at, digest="a" * 64,
                status="approved", created_at=gate.created_at,
            )


class EnvironmentMatrixTests(EnvironmentRunCase):
    """A matrix deployment: each cell waits behind its own gate."""

    workflow = WORKFLOW.replace(
        "    environment: production\n",
        "    environment: production\n    strategy:\n      matrix:\n        target: [one, two]\n",
    )

    def test_rejecting_a_fail_fast_matrix_fails_one_cell_and_cancels_the_rest(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(len(self.listed_gates(attempt).split(",")), 2)
        resp = self.decide(attempt, self.owner, state="rejected")
        self.assertEqual(resp.status_code, 200, resp.content)
        cells = self.rows(attempt, "deploy")
        self.assertEqual(
            sorted((c.status, c.reason) for c in cells),
            [("cancelled", "fail_fast"), ("failed", "environment_rejected")],
        )
        self.assertEqual(sorted(i["status"] for i in resp.json()["items"]), ["cancelled", "rejected"])
        self.assertEqual(self.owner.get(self.pending_url(attempt)).json()["items"], [])

    def test_approving_a_matrix_releases_every_cell(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        self.run_job("deploy")
        self.run_job("deploy")
        self.run_job("after")


class EnvironmentConcurrencyTests(EnvironmentRunCase):
    """A deployment that also waits for a job-level concurrency group."""

    workflow = WORKFLOW.replace(
        "    environment: production\n", "    environment: production\n    concurrency: shared-production\n"
    )

    def test_waiting_for_review_does_not_use_the_run_deadline_behind_a_group(self):
        self.environment(reviewers="lab")
        self.start()
        second = self.start()
        job = self.job(second)
        self.assertEqual(job.concurrency_slots.get().status, "pending")
        later = timezone.now() + timedelta(seconds=job.pool.run_timeout_seconds + 1)
        with patch("hosting.actions.workers.timezone.now", return_value=later), self.captureOnCommitCallbacks(
            execute=True
        ):
            actions_workers.reconcile(repo=self.repo_row)
        job.refresh_from_db()
        self.assertEqual((job.status, job.reason), ("waiting", "environment_pending"))
        self.assertEqual(ActionEnvironmentGate.objects.get(job=job).status, "pending")


class EnvironmentSyntaxTests(m5.M5Helpers, LandingCase):
    def validate(self, environment_yaml):
        workflow = WORKFLOW.replace("    environment: production\n", environment_yaml)
        commit = self.commit_files({WORKFLOW_PATH: workflow}, "change environment")
        resp = self.owner.post(
            self.actions_url + "/validate",
            json.dumps({"path": WORKFLOW_PATH, "ref": commit}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        body = resp.json()
        return body["status"], sorted((d.get("code"), d.get("capability")) for d in body.get("diagnostics") or [])

    def test_only_literal_names_are_supported(self):
        self.assertEqual(self.validate("    environment: production\n"), ("valid", []))
        self.assertEqual(self.validate("    environment:\n      name: production\n"), ("valid", []))
        self.assertEqual(
            self.validate("    environment: ${{ github.ref_name }}\n"),
            ("unsupported", [("environment-expression", "environment.expression")]),
        )
        self.assertEqual(
            self.validate("    environment:\n      name: production\n      url: https://example.test\n"),
            ("valid", []),
        )
        self.assertEqual(
            self.validate("    environment:\n      name: production\n      url: ${{ vars.URL }}\n      deployment: false\n"),
            ("valid", []),
        )
        # The schema check reports these too; only the environment diagnostic is asserted.
        status, diagnostics = self.validate("    environment:\n      name: production\n      url: [a]\n")
        self.assertEqual(status, "invalid")
        self.assertIn(("environment-url", "job.environment"), diagnostics)
        self.assertEqual(
            self.validate("    environment:\n      name: production\n      deployment: ${{ inputs.d }}\n"),
            ("unsupported", [("environment-option", "environment.deployment")]),
        )
        status, diagnostics = self.validate("    environment:\n      name: production\n      deployment: 'no'\n")
        self.assertEqual(status, "invalid")
        self.assertIn(("environment-deployment", "job.environment"), diagnostics)
        status, diagnostics = self.validate("    environment: has space\n")
        self.assertEqual((status, diagnostics), ("invalid", [("environment-name", "job.environment")]))


class EnvironmentVariableTests(EnvironmentRunCase):
    """Environment variables: their API, SQL rules, and the `vars` a job that names the
    environment runs with."""

    def vars_url(self, name="production"):
        return f"{self.actions_url}/environments/{name}/variables"

    def put_var(self, variable, value, version, client=None, name="production"):
        return (client or self.owner).post(
            f"{self.vars_url(name)}/{variable}",
            json.dumps({"request_id": key(), "value": value, "version": str(version)}),
            content_type="application/json",
        )

    def delete_var(self, variable, version, client=None):
        return (client or self.owner).post(
            f"{self.vars_url()}/{variable}/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )

    def repo_var(self, name, value):
        resp = self.owner.post(
            f"{self.actions_url}/variables/{name}",
            json.dumps({"request_id": key(), "value": value, "version": "0"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_each_write_advances_the_environment_version(self):
        version = self.environment()
        self.error(self.put_var("TARGET", "eu", version - 1), 409, "actions_environment_conflict")
        self.error(self.put_var("TARGET", "eu", version, name="staging"), 404, "not_found")
        created = self.put_var("target", "eu", version).json()
        self.assertEqual((created["name"], created["environment"]), ("TARGET", "production"))
        self.assertGreater(created["version"], version)
        self.error(self.put_var("TARGET", "us", version), 409, "actions_environment_conflict")
        replaced = self.put_var("TARGET", "us", created["version"]).json()
        self.assertGreater(replaced["version"], created["version"])
        self.assertEqual(self.member.get(f"{self.actions_url}/environments/production").json()["version"], replaced["version"])

        listed = self.member.get(self.vars_url()).json()
        self.assertEqual(listed["version"], replaced["version"])
        self.assertEqual([(i["name"], i["size"]) for i in listed["items"]], [("TARGET", 2)])
        self.assertNotIn("value", listed["items"][0])
        self.assertEqual(self.member.get(f"{self.vars_url()}/target").json()["value"], "us")

        self.error(self.put_var("TARGET", "x", replaced["version"], client=self.member), 403, "forbidden")
        self.error(self.delete_var("TARGET", replaced["version"], client=self.member), 403, "forbidden")
        self.assertEqual(add_user("sam").get(self.vars_url()).status_code, 404)
        for bad in ("1X", "GITHUB_X", "has-dash"):
            with self.subTest(name=bad):
                self.assertIn(self.put_var(bad, "v", replaced["version"]).status_code, (400, 404))
        self.error(self.put_var("OTHER", "", replaced["version"]), 400, "invalid_input")

        removed = self.delete_var("TARGET", replaced["version"]).json()
        self.assertTrue(removed["deleted"])
        self.assertGreater(removed["version"], replaced["version"])
        self.error(self.delete_var("TARGET", removed["version"]), 404, "not_found")

        audit = list(
            Audit.objects.filter(action__contains="environment variable").order_by("pk").values_list("action", "subject")
        )
        self.assertEqual(
            audit,
            [
                ("Create Actions environment variable", "production TARGET"),
                ("Update Actions environment variable", "production TARGET"),
                ("Delete Actions environment variable", "production TARGET"),
            ],
        )

    def test_an_environment_holds_100_variables_and_256_kib(self):
        version = self.environment()
        for n in range(100):
            version = self.put_var(f"V{n}", "x", version).json()["version"]
        self.error(self.put_var("ONE_MORE", "x", version), 409, "actions_variable_limit")
        # Replacing an existing variable is still allowed at the count limit.
        version = self.put_var("V0", "y", version).json()["version"]
        big = "z" * (48 * 1024)
        for n in range(5):
            version = self.put_var(f"V{n}", big, version).json()["version"]
        # Five 48 KiB values plus 95 small ones fit; a sixth crosses 256 KiB.
        self.error(self.put_var("V5", big, version), 409, "actions_variable_limit")

    def test_deleting_an_environment_deletes_its_variables(self):
        version = self.environment()
        version = self.put_var("TARGET", "eu", version).json()["version"]
        resp = self.owner.post(
            f"{self.actions_url}/environments/production/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(ActionEnvironmentVariable.objects.exists())

    def test_sql_writes_advance_the_version_and_keep_the_limits(self):
        self.environment()
        env = ActionEnvironment.objects.get()
        user = self.repo_row.owner
        now = timezone.now()
        row = dict(environment=env, repo=self.repo_row, name="A", value="v", updated_by=user, created_at=now, updated_at=now)

        def insert(**fields):
            with transaction.atomic():
                return ActionEnvironmentVariable.objects.create(**{**row, **fields})

        before = env.version
        created = insert()
        env.refresh_from_db()
        self.assertEqual(env.version, ActionSettingsClock.objects.get().revision)
        self.assertGreater(env.version, before)
        for bad in ({"name": "a"}, {"name": "GITHUB_X"}, {"name": "1A"}, {"value": ""}, {"value": "x" * 49153}, {"name": "A"}):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError):
                insert(**bad)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentVariable.objects.filter(pk=created.pk).update(name="B")
        before = env.version
        ActionEnvironmentVariable.objects.filter(pk=created.pk).update(value="w")
        env.refresh_from_db()
        self.assertGreater(env.version, before)
        before = env.version
        ActionEnvironmentVariable.objects.filter(pk=created.pk).delete()
        env.refresh_from_db()
        self.assertGreater(env.version, before)

        big = "z" * (48 * 1024)
        for n in range(5):
            insert(name=f"B{n}", value=big)
        with self.assertRaises(IntegrityError):
            insert(name="B5", value=big)
        with self.assertRaises(IntegrityError):
            insert(name="OTHER", environment=env, repo=Repository.objects.create(owner=user, name="other"))

    def test_snapshots_are_written_once_at_the_current_revision(self):
        self.environment()
        env = ActionEnvironment.objects.get()
        now = timezone.now()
        fields = dict(repo=self.repo_row, environment_pk=env.pk, variables={}, created_at=now)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSnapshot.objects.create(revision=env.version + 1, **fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSnapshot.objects.create(revision=env.version, **{**fields, "variables": []})
        snap = ActionEnvironmentSnapshot.objects.create(revision=env.version, **fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSnapshot.objects.create(revision=env.version, **fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSnapshot.objects.filter(pk=snap.pk).update(variables={"A": "b"})
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionEnvironmentSnapshot.objects.filter(pk=snap.pk).delete()

    def test_a_snapshot_must_hold_exactly_the_environment_values(self):
        version = self.environment()
        version = self.put_var("TARGET", "eu", version).json()["version"]
        version = self.put_var("REGION", "west", version).json()["version"]
        env = ActionEnvironment.objects.get()
        fields = dict(repo=self.repo_row, environment_pk=env.pk, revision=env.version, created_at=timezone.now())
        for bad in (
            {"TARGET": "other", "REGION": "west"},
            {"TARGET": "eu"},
            {"TARGET": "eu", "REGION": "west", "EXTRA": "x"},
            {"TARGET": "eu", "REGION": 1},
            {"TARGET": "eu", "REGION": None},
        ):
            with self.subTest(bad=bad), self.assertRaises(IntegrityError), transaction.atomic():
                ActionEnvironmentSnapshot.objects.create(variables=bad, **fields)
        with connection.cursor() as cursor:
            # A duplicate key cannot stand in for a missing one.
            with self.assertRaises(IntegrityError), transaction.atomic():
                cursor.execute(
                    "INSERT INTO hosting_actionenvironmentsnapshot(repo_id,environment_pk,revision,variables,created_at)"
                    " VALUES(%s,%s,%s,%s,%s)",
                    [self.repo_row.pk, env.pk, env.version, '{"TARGET":"eu","TARGET":"eu"}', timezone.now()],
                )
        ActionEnvironmentSnapshot.objects.create(variables={"REGION": "west", "TARGET": "eu"}, **fields)

    def test_a_job_naming_the_environment_reads_its_values_first(self):
        self.repo_var("TARGET", "repo")
        self.repo_var("COLOR", "teal")
        version = self.environment()
        version = self.put_var("TARGET", "production", version).json()["version"]
        version = self.put_var("REGION", "eu", version).json()["version"]
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        attempt = ActionAttempt.objects.get(run_id=resp.json()["id"])
        with self.captureOnCommitCallbacks(execute=True):
            build = self.poll(self.token, scope := next(self.scopes))
            self.assertEqual(build["plan"]["vars"], {"COLOR": "teal", "TARGET": "repo"})
            self.drive(self.token, build, scope)
        with self.captureOnCommitCallbacks(execute=True):
            deploy = self.poll(self.token, scope := next(self.scopes))
            self.assertEqual(deploy["plan"]["vars"], {"COLOR": "teal", "REGION": "eu", "TARGET": "production"})
            self.drive(self.token, deploy, scope)
        # The job keeps the values its gate opened with, even after the environment changes.
        self.put_var("TARGET", "changed", version)
        self.assertEqual(environments.job_vars(self.job(attempt))["TARGET"], "production")
        self.assertEqual(environments.job_vars(self.job(attempt, "build"))["TARGET"], "repo")

    def test_a_variable_write_fails_jobs_waiting_on_the_environment(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.put_var("TARGET", "eu", version).status_code, 200)
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )

    def test_a_variable_written_in_sql_after_approval_stops_the_launch(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        env = ActionEnvironment.objects.get()
        now = timezone.now()
        ActionEnvironmentVariable.objects.create(
            environment=env, repo=self.repo_row, name="TARGET", value="eu",
            updated_by=self.repo_row.owner, created_at=now, updated_at=now,
        )
        self.nothing_claimable()
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )


class EnvironmentStepConditionTests(EnvironmentRunCase):
    """The server checks a claimed step skip with the same merged `vars` the job ran with."""

    workflow = WORKFLOW.replace(
        "      - run: echo deploy\n",
        "      - if: ${{ vars.TARGET == 'production' }}\n        run: echo deploy\n"
        "      - if: ${{ vars.TARGET != 'production' }}\n        run: echo elsewhere\n",
    )

    def test_a_step_condition_reads_the_environment_value(self):
        EnvironmentVariableTests.repo_var(self, "TARGET", "repo")
        version = self.environment()
        resp = self.owner.post(
            f"{self.actions_url}/environments/production/variables/TARGET",
            json.dumps({"request_id": key(), "value": "production", "version": str(version)}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt = self.start()
        main = {"phase": "main"}
        with self.captureOnCommitCallbacks(execute=True):
            job = self.poll(self.token, scope := next(self.scopes))
            self.assertEqual(job["plan"]["job_id"], "deploy")
            responses = self.observe(
                self.token,
                job,
                scope,
                [
                    ("step_start", {"ordinal": 1, **main}),
                    ("step_end", {"ordinal": 1, **main, "exit_code": 0}),
                    ("step_skip", {"ordinal": 2, **main}),
                    ("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}),
                    ("complete", {}),
                ],
            )
        self.assertEqual([r.status_code for r in responses], [200] * len(responses), responses[-1].content)
        deploy = self.job(attempt)
        self.assertEqual(deploy.status, "succeeded")
        self.assertEqual([(s.ordinal, s.status) for s in deploy.steps.order_by("ordinal")], [(1, "completed"), (2, "skipped")])
