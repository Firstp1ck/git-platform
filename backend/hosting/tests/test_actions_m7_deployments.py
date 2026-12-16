"""M7 item 39: deployment records of jobs that name an environment."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.utils import timezone

from hosting.actions import deployments, grants
from hosting.models import (
    ActionCompatFailure,
    ActionDeployment,
    ActionDeploymentStatus,
    ActionEnvironmentGate,
    ActionJob,
)

from .test_actions_m6_artifact_rpc import Running
from .test_actions_m7_environments import WORKFLOW, EnvironmentRunCase
from .test_reviews import key

DEPLOY = WORKFLOW.replace(
    "    environment: production\n",
    "    environment:\n      name: production\n      url: ${{ steps.publish.outputs.url }}\n",
).replace(
    "jobs:\n",
    "permissions:\n  deployments: write\n  contents: read\njobs:\n",
    1,
).replace("      - run: echo deploy\n", "      - id: publish\n        run: echo deploy\n")
NO_DEPLOYMENT = WORKFLOW.replace(
    "    environment: production\n",
    "    environment:\n      name: production\n      deployment: false\n",
)


class Job(Running):
    def finish(self, exit_code=0, completion=None):
        for step in self.claimed["plan"]["steps"]:
            self.observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            self.observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": exit_code})
        self.observe("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        self.observe("complete", completion or {})


class DeploymentTests(EnvironmentRunCase):
    workflow = DEPLOY

    def setUp(self):
        # The default repository ceiling stops at deployments: read; the compatibility tests need
        # a job whose approval reached write.
        self.enterContext(patch.dict(grants.DEFAULT_REPO_POLICY_CEILING, {"deployments": "write"}))
        super().setUp()

    def claim(self, job_id="deploy"):
        job = Job(self, next(self.scopes))
        self.assertEqual(job.job.job_id, job_id)
        return job

    def deployments(self, client=None, **query):
        resp = (client or self.member).get(f"{self.actions_url}/deployments", query)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["items"]

    def deployment(self, pk, client=None):
        resp = (client or self.member).get(f"{self.actions_url}/deployments/{pk}")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def states(self, pk):
        return [status["state"] for status in self.deployment(pk)["statuses"]]

    def finish_deploy(self, url="https://prod.example.test/app", exit_code=0):
        job = self.claim()
        with self.captureOnCommitCallbacks(execute=True):
            job.finish(exit_code, {"environment_url": url} if url is not None else None)
        return job

    def test_a_reviewed_deployment_keeps_its_provenance_and_history(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        deploy = self.job(attempt)
        self.assertEqual(
            (deploy.plan["environment"], deploy.plan["environment_url"], deploy.plan["deployment"]),
            ("production", "${{ steps.publish.outputs.url }}", True),
        )
        gate = ActionEnvironmentGate.objects.get(job=deploy)
        row = ActionDeployment.objects.get(job=deploy)
        self.assertEqual(
            (row.gate_id, row.environment_name, row.revision, row.digest, row.sha, row.actor.username, row.url),
            (gate.pk, "production", version, gate.digest, self.commit, "alex", ""),
        )
        listed = self.deployments()
        self.assertEqual([(item["id"], item["state"], item["reviewer"]) for item in listed], [(row.pk, "waiting", None)])

        self.assertEqual(self.decide(attempt, self.owner, comment="ship it").status_code, 200)
        self.assertEqual(self.states(row.pk), ["waiting", "queued"])
        self.finish_deploy()
        detail = self.deployment(row.pk)
        self.assertEqual([s["state"] for s in detail["statuses"]], ["waiting", "queued", "in_progress", "success"])
        self.assertEqual(
            (detail["state"], detail["reviewer"], detail["comment"], detail["url"], detail["run_id"], detail["job"]),
            ("success", "lab", "ship it", "https://prod.example.test/app", attempt.run_id, "deploy"),
        )
        self.assertEqual(detail["statuses"][-1]["environment_url"], "https://prod.example.test/app")
        self.assertEqual(self.deployments(environment="PRODUCTION")[0]["id"], row.pk)
        self.assertEqual(self.deployments(environment="staging"), [])
        self.error(self.member.get(f"{self.actions_url}/deployments/{row.pk + 1}"), 404, "not_found")
        self.error(self.member.get(f"{self.actions_url}/deployments", {"other": "1"}), 400, "invalid_input")

    def test_rejection_and_cancellation_end_the_deployment(self):
        self.environment(reviewers="lab")
        rejected = self.start()
        self.assertEqual(self.decide(rejected, self.owner, state="rejected").status_code, 200)
        row = ActionDeployment.objects.get(job=self.job(rejected))
        detail = self.deployment(row.pk)
        self.assertEqual([s["state"] for s in detail["statuses"]], ["waiting", "failure"])
        self.assertEqual(detail["statuses"][-1]["description"], "environment_rejected")

        cancelled = self.start()
        resp = self.owner.post(
            f"{self.actions_url}/runs/{cancelled.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.states(ActionDeployment.objects.get(job=self.job(cancelled)).pk), ["waiting", "error"])

    def test_a_later_success_makes_the_earlier_deployment_inactive(self):
        self.environment()
        first_attempt = self.start()
        self.finish_deploy()
        self.run_job("after")
        second_attempt = self.start()
        self.finish_deploy("http://127.0.0.1:8080/")
        first = ActionDeployment.objects.get(job=self.job(first_attempt))
        second = ActionDeployment.objects.get(job=self.job(second_attempt))
        self.assertEqual(self.states(first.pk), ["queued", "in_progress", "success", "inactive"])
        self.assertEqual(self.states(second.pk), ["queued", "in_progress", "success"])
        self.assertEqual([(i["id"], i["state"]) for i in self.deployments()], [(second.pk, "success"), (first.pk, "inactive")])
        self.assertEqual(ActionDeployment.objects.get(pk=second.pk).url, "http://127.0.0.1:8080/")

    def test_a_timer_shows_waiting_until_it_runs_out(self):
        self.environment(wait_timer="5")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        self.assertEqual(self.states(row.pk), ["waiting"])
        gate = row.gate
        later = gate.release_at + timedelta(seconds=1)
        with patch.object(timezone, "now", return_value=later):
            self.assertEqual(self.states(row.pk), ["waiting", "queued"])

    def test_only_safe_urls_are_kept(self):
        for url in ("http://example.test/", "javascript:alert(1)", "https://a b.test/", "https://", "ftp://x.test", "x" * 600):
            with self.subTest(url=url):
                self.assertIsNone(deployments.acceptable_url(url))
        for url in ("https://prod.example.test/a?b=c", "http://localhost", "http://127.0.0.1:3000/x"):
            with self.subTest(url=url):
                self.assertEqual(deployments.acceptable_url(url), url)
        self.environment()
        attempt = self.start()
        self.finish_deploy("http://example.test/")
        row = ActionDeployment.objects.get(job=self.job(attempt))
        self.assertEqual((row.url, self.deployment(row.pk)["state"]), ("", "success"))

    def test_a_failed_deployment_keeps_its_url(self):
        self.environment()
        attempt = self.start()
        self.finish_deploy(exit_code=1)
        row = ActionDeployment.objects.get(job=self.job(attempt))
        self.assertEqual((row.url, self.states(row.pk)[-1]), ("https://prod.example.test/app", "failure"))

    def test_the_job_posts_statuses_only_for_its_own_runs_deployments(self):
        self.environment()
        earlier = self.start()
        self.finish_deploy()
        self.run_job("after")
        other = ActionDeployment.objects.get(job=self.job(earlier))
        attempt = self.start()
        job = self.claim()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        api = f"/_actions/api/v3/repos/{self.repo_row.owner.username}/{self.repo_row.name}/deployments"
        auth = {"HTTP_AUTHORIZATION": f"Bearer {job.github_token}"}

        def post(pk, **body):
            return self.client.post(f"{api}/{pk}/statuses", json.dumps(body), content_type="application/json", **auth)

        resp = post(row.pk, state="in_progress", environment="staging", description="rolling", log_url="https://ci.example.test/1")
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["environment"], "production")
        self.assertEqual(self.client.get(f"{api}/{row.pk}/statuses", **auth).json()["items"][0]["state"], "in_progress")
        self.assertEqual(post(row.pk, state="success", target_url="http://example.test").status_code, 422)
        self.assertEqual(post(other.pk, state="success").status_code, 404)
        self.assertEqual(post(row.pk + 99, state="success").status_code, 404)
        self.assertEqual(self.client.get(f"{api}/{row.pk + 99}/statuses", **auth).status_code, 404)
        self.assertEqual(
            ActionCompatFailure.objects.filter(job=job.job, code="deployment_not_found").count(), 2
        )
        posted = [s for s in self.deployment(row.pk)["statuses"] if s["source"] == "job"]
        self.assertEqual([(s["state"], s["description"], s["log_url"]) for s in posted], [("in_progress", "rolling", "https://ci.example.test/1")])
        self.assertEqual(ActionDeploymentStatus.objects.filter(deployment_id=other.pk).count(), 0)

    def test_sql_keeps_deployments_bound_and_statuses_append_only(self):
        self.environment()
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        fields = {f.attname: getattr(row, f.attname) for f in ActionDeployment._meta.concrete_fields if f.attname != "id"}
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.create(**{**fields, "job_id": self.job(attempt, "build").pk})
        for change in ({"digest": "0" * 64}, {"environment_name": "other"}, {"created_at": row.created_at + timedelta(seconds=1)}, {"url": "http://example.test"}):
            with self.subTest(update=change), self.assertRaises(IntegrityError), transaction.atomic():
                ActionDeployment.objects.filter(pk=row.pk).update(**change)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).delete()
        ActionDeployment.objects.filter(pk=row.pk).update(url="https://first.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).update(url="https://second.test")

        status = {"repo": self.repo_row, "deployment_id": row.pk, "run_id": attempt.run_id, "environment": "production", "state": "success"}
        made = ActionDeploymentStatus.objects.create(**status)
        for change in ({"deployment_id": row.pk + 99}, {"environment": "staging"}, {"run_id": attempt.run_id + 99}):
            with self.subTest(status=change), self.assertRaises(IntegrityError), transaction.atomic():
                ActionDeploymentStatus.objects.create(**{**status, **change})
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.filter(pk=made.pk).update(state="failure")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.filter(pk=made.pk).delete()

    def test_the_url_closes_when_the_job_finishes(self):
        self.environment()
        attempt = self.start()
        self.finish_deploy(url=None)
        row = ActionDeployment.objects.get(job=self.job(attempt))
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).update(url="https://late.test")


class NoDeploymentTests(EnvironmentRunCase):
    workflow = NO_DEPLOYMENT

    def test_deployment_false_keeps_the_gate_without_a_record(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        deploy = self.job(attempt)
        self.assertEqual((deploy.status, deploy.reason, deploy.plan["deployment"]), ("waiting", "environment_pending", False))
        self.assertTrue(ActionEnvironmentGate.objects.filter(job=deploy).exists())
        self.assertFalse(ActionDeployment.objects.exists())
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        self.run_job("deploy")
        self.assertEqual(ActionJob.objects.get(pk=deploy.pk).status, "succeeded")
        self.assertFalse(ActionDeployment.objects.exists())

    def test_sql_inserts_only_a_deployment_that_copies_its_gate(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        deploy = self.job(attempt)
        gate = ActionEnvironmentGate.objects.get(job=deploy)
        fields = {
            "repo_id": deploy.repo_id,
            "job_id": deploy.pk,
            "gate_id": gate.pk,
            "environment_pk": gate.environment_pk,
            "environment_name": gate.environment_name,
            "environment_key": gate.environment_name.lower(),
            "revision": gate.revision,
            "digest": gate.digest,
            "sha": self.commit,
            "ref": deploy.plan["github"].get("ref") or "",
            "actor_id": attempt.actor_id,
            "created_at": gate.created_at,
        }
        for change in (
            {"digest": "0" * 64},
            {"sha": "1" * 40},
            {"ref": "refs/heads/other"},
            {"revision": gate.revision + 1},
            {"environment_name": "Production"},
            {"environment_key": "other"},
            {"environment_pk": gate.environment_pk + 1},
            {"actor_id": self.job(attempt).attempt.run.repo.owner_id},
            {"created_at": gate.created_at + timedelta(seconds=1)},
            {"url": "https://x.test"},
            {"job_id": self.job(attempt, "build").pk},
        ):
            with self.subTest(change=change), self.assertRaises(IntegrityError), transaction.atomic():
                ActionDeployment.objects.create(**{**fields, **change})
        ActionDeployment.objects.create(**fields)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.create(**fields)
