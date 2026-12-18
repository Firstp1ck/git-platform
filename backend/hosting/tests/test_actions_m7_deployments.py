"""M7 item 39: deployment records of jobs that name an environment."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from hosting.actions import deployments, grants
from hosting.models import (
    ActionCompatFailure,
    ActionDeployment,
    ActionDeploymentStatus,
    ActionEnvironmentGate,
    ActionJob,
    Repository,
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
        self.enterContext(patch.dict(grants.APPROVABLE_CEILING, {"deployments": "write"}))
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

    def test_a_cancelled_timer_stays_ended_after_the_timer(self):
        self.environment(wait_timer="5")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        resp = self.owner.post(
            f"{self.actions_url}/runs/{attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.states(row.pk), ["waiting", "error"])
        with patch.object(timezone, "now", return_value=row.gate.release_at + timedelta(seconds=1)):
            self.assertEqual(self.states(row.pk), ["waiting", "error"])
            self.assertEqual(self.deployments()[0]["state"], "error")

    def test_invalidation_keeps_the_release_that_happened(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        self.assertEqual(self.states(row.pk), ["waiting", "queued"])
        with self.captureOnCommitCallbacks(execute=True):
            self.environment(version, reviewers="lab", wait_timer="1")
        self.assertEqual(ActionEnvironmentGate.objects.get(pk=row.gate_id).status, "invalidated")
        self.assertEqual(self.states(row.pk), ["waiting", "queued", "failure"])

    def test_an_undecided_review_never_released(self):
        version = self.environment(reviewers="lab")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        with self.captureOnCommitCallbacks(execute=True):
            self.environment(version, reviewers="lab", wait_timer="1")
        self.assertEqual(ActionEnvironmentGate.objects.get(pk=row.gate_id).status, "invalidated")
        self.assertEqual(self.states(row.pk), ["waiting", "failure"])

    def test_an_invalidated_timer_never_released(self):
        version = self.environment(wait_timer="5")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        with self.captureOnCommitCallbacks(execute=True):
            self.environment(version, wait_timer="6")
        with patch.object(timezone, "now", return_value=row.gate.release_at + timedelta(seconds=1)):
            self.assertEqual(self.states(row.pk), ["waiting", "failure"])

    def test_overlapping_deployments_are_replaced_in_completion_order(self):
        self.environment()
        earliest = self.start()
        self.finish_deploy()
        self.run_job("after")
        first = self.start()
        slow = self.claim()
        second = self.start()
        self.finish_deploy()
        with self.captureOnCommitCallbacks(execute=True):
            slow.finish(completion={"environment_url": "https://slow.example.test"})
        a = ActionDeployment.objects.get(job=self.job(first))
        b = ActionDeployment.objects.get(job=self.job(second))
        # B was created after A but finished first, so B replaced the earliest deployment.
        replaced = self.deployment(ActionDeployment.objects.get(job=self.job(earliest)).pk)["statuses"][-1]
        self.assertEqual((replaced["state"], replaced["description"]), ("inactive", f"Replaced by deployment {b.pk}."))
        # A finished after B, so A replaced B; A's own success is not undone by B.
        self.assertEqual(self.states(a.pk), ["queued", "in_progress", "success"])
        self.assertEqual(self.states(b.pk), ["queued", "in_progress", "success", "inactive"])
        self.assertIn(f"deployment {a.pk}", self.deployment(b.pk)["statuses"][-1]["description"])
        self.run_job("after")
        self.run_job("after")
        third = self.start()
        self.finish_deploy()
        c = ActionDeployment.objects.get(job=self.job(third))
        detail = self.deployment(a.pk)
        self.assertEqual([s["state"] for s in detail["statuses"]], ["queued", "in_progress", "success", "inactive"])
        self.assertIn(f"deployment {c.pk}", detail["statuses"][-1]["description"])
        self.assertEqual(self.states(b.pk)[-1], "inactive")
        self.assertEqual(self.states(c.pk)[-1], "success")

    def test_a_mixed_case_scheme_is_dropped_and_the_job_still_finishes(self):
        self.environment()
        attempt = self.start()
        self.finish_deploy("HTTPS://prod.example.test/app")
        deploy = self.job(attempt)
        row = ActionDeployment.objects.get(job=deploy)
        self.assertEqual((deploy.status, row.url, self.states(row.pk)[-1]), ("succeeded", "", "success"))

    def test_every_acceptable_url_is_one_the_database_stores(self):
        candidates = (
            "https://prod.example.test/a?b=c",
            "HTTPS://prod.example.test/",
            "Https://prod.example.test/",
            "https://PROD.example.test/",
            "http://localhost",
            "http://localhost:3000/x",
            "http://localhost/x",
            "http://localhost?x=1",
            "http://localhost#top",
            "http://LOCALHOST/",
            "HTTP://localhost/",
            "http://127.0.0.1",
            "http://127.0.0.1?x",
            "http://127.0.0.1:8080/",
            "http://localhost.example.test/",
            "http://localhost@example.test/",
        )
        self.environment()
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        for url in candidates:
            with self.subTest(url=url), transaction.atomic():
                accepted = deployments.acceptable_url(url) is not None
                try:
                    with transaction.atomic():
                        stored = ActionDeployment.objects.filter(pk=row.pk).update(url=url) == 1
                except IntegrityError:
                    stored = False
                if accepted:
                    self.assertTrue(stored)
                transaction.set_rollback(True)
        self.assertEqual(
            [url for url in candidates if deployments.acceptable_url(url)],
            ["https://prod.example.test/a?b=c", "https://PROD.example.test/", "http://localhost",
             "http://localhost:3000/x", "http://localhost/x", "http://127.0.0.1", "http://127.0.0.1:8080/"],
        )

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
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).update(url="http://example.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).delete()
        ActionDeployment.objects.filter(pk=row.pk).update(url="https://first.test")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeployment.objects.filter(pk=row.pk).update(url="https://second.test")

        job = self.job(attempt)
        status = {
            "repo": self.repo_row,
            "deployment_id": row.pk,
            "run_id": attempt.run_id,
            "job": job,
            "environment": "production",
            "state": "success",
        }
        made = ActionDeploymentStatus.objects.create(**status)
        for change in (
            {"deployment_id": row.pk + 99},
            {"environment": "staging"},
            {"run_id": attempt.run_id + 99},
            {"job": None},
        ):
            with self.subTest(status=change), self.assertRaises(IntegrityError), transaction.atomic():
                ActionDeploymentStatus.objects.create(**{**status, **change})
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.filter(pk=made.pk).update(state="failure")
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.filter(pk=made.pk).delete()

    def test_sql_refuses_identity_changes_even_with_a_valid_first_url(self):
        # Reviews keep every deploy job waiting, so three attempts can start side by side.
        self.environment(reviewers="lab")
        attempt = self.start()
        other_attempt = self.start()
        waiting = self.start()
        row = ActionDeployment.objects.get(job=self.job(other_attempt))
        other = ActionDeployment.objects.get(job=self.job(attempt))
        repo = Repository.objects.create(owner=self.repo_row.owner, name="elsewhere")
        url = "https://first.test"
        # Each change rides along with an otherwise allowed first URL on a still waiting job, and
        # the error must name the update guard, which runs before unique and foreign-key checks.
        # Foreign keys point at real rows; the replacement job is still waiting too.
        for change in (
            {"id": row.pk + 1000},
            {"repo_id": repo.pk},
            {"job_id": self.job(waiting).pk},
            {"gate_id": other.gate_id},
            {"environment_pk": row.environment_pk + 1},
            {"environment_name": "Production"},
            {"environment_key": "other"},
            {"revision": row.revision + 1},
            {"digest": "0" * 64},
            {"sha": "1" * 40},
            {"ref": "refs/heads/other"},
            {"actor_id": self.repo_row.owner_id},
            {"created_at": row.created_at + timedelta(seconds=1)},
        ):
            with (
                self.subTest(update=change),
                self.assertRaisesMessage(IntegrityError, "action_deployment_update"),
                transaction.atomic(),
            ):
                ActionDeployment.objects.filter(pk=row.pk).update(url=url, **change)
        self.assertEqual(self.job(waiting).status, "waiting")
        self.assertNotEqual(row.actor_id, self.repo_row.owner_id)
        self.assertEqual(ActionDeployment.objects.filter(pk=row.pk).update(url=url), 1)

    def test_sql_binds_a_status_to_its_posting_job(self):
        self.environment()
        first = self.start()
        self.finish_deploy()
        self.run_job("after")
        second = self.start()
        row = ActionDeployment.objects.get(job=self.job(first))
        status = {
            "repo": self.repo_row,
            "deployment_id": row.pk,
            "run": first.run,
            "environment": row.environment_name,
            "state": "success",
        }
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.create(**status, job=self.job(second))
        ActionDeploymentStatus.objects.create(**status, job=self.job(first, "after"))

    def test_history_ignores_statuses_of_other_runs(self):
        self.environment()
        earlier = self.start()
        self.finish_deploy()
        self.run_job("after")
        attempt = self.start()
        row = ActionDeployment.objects.get(job=self.job(attempt))
        # Before 0038 the compatibility API stored statuses for any deployment ID; such a row can
        # name a deployment created later by another run. The trigger refuses it today, so it is
        # dropped for this transaction only.
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER action_deployment_status_insert")
            ActionDeploymentStatus.objects.create(
                repo=self.repo_row, deployment_id=row.pk, run=earlier.run, job=self.job(earlier),
                environment="production", state="failure",
            )
            self.assertEqual(self.states(row.pk), ["queued"])
            transaction.set_rollback(True)
        self.assertEqual(ActionDeploymentStatus.objects.count(), 0)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ActionDeploymentStatus.objects.create(
                repo=self.repo_row, deployment_id=row.pk, run=earlier.run, job=self.job(earlier),
                environment="production", state="failure",
            )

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
