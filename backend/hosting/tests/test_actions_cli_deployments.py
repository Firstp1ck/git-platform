"""Exercise gp against real member responses with disposable runs and a mocked receiver."""

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from hosting import receiver
from hosting.actions import grants
from hosting.models import (
    ActionDeployment,
    ActionDeploymentAttempt,
    ActionDeploymentRequest,
    ActionDeploymentResolution,
    ActionDeploymentStatus,
    ActionEnvironmentGate,
    ActionJob,
    Audit,
    Grant,
    Receipt,
)

from .test_actions_cli_contract import ROOT
from .test_actions_m7_deployment_reconciliation import ACCEPTED, ReconcileCase
from .test_actions_m7_deployments import DEPLOY


def snapshot():
    return [
        list(model.objects.order_by("pk").values())
        for model in (
            ActionDeployment,
            ActionDeploymentStatus,
            ActionDeploymentRequest,
            ActionDeploymentAttempt,
            ActionDeploymentResolution,
            ActionJob,
            ActionEnvironmentGate,
            Audit,
            Receipt,
        )
    ]


class DeploymentReads(ReconcileCase):
    def read(self, verb, *options, denied=False):
        with patch.object(sys, "path", [str(ROOT / "cli"), *sys.path]):
            import gp

        token = self.member.defaults["HTTP_AUTHORIZATION"].split()[1]
        replies = []

        def exchange(origin, credential, path, body, action, **kwargs):
            self.assertTrue(credential == token)
            self.assertIsNone(body)
            response = self.member.get(path)
            replies.append(response.json())
            return response.status_code, replies[-1]

        before = snapshot()
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(
                os.environ, {"HOME": str(self.root), "GIT_PLATFORM_TOKEN": token}, clear=True
            ),
            patch.object(gp, "exchange", side_effect=exchange) as call,
            patch.object(receiver, "send") as send,
            patch.object(receiver, "query") as query,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = gp.main(
                ["--json", "actions", "deployment", verb, str(self.repo_row.pk), *map(str, options)]
            )
        self.assertEqual(code, 1 if denied else 0, err.getvalue())
        call.assert_called_once()
        send.assert_not_called()
        query.assert_not_called()
        self.assertEqual(snapshot(), before)
        if denied:
            self.assertEqual(out.getvalue(), "")
            self.assertIn(json.loads(err.getvalue())["status"], (403, 404))
            return
        self.assertEqual(json.loads(out.getvalue()), replies[0])
        return replies[0]


class DeploymentCommands(DeploymentReads):
    def test_review_history_filter_and_membership_loss(self):
        self.environment(reviewers="lab")
        attempt = self.start()
        pk = ActionDeployment.objects.get(job=self.job(attempt)).pk
        self.assertEqual(self.read("show", pk)["state"], "waiting")
        self.assertEqual(self.decide(attempt, self.owner, state="rejected").status_code, 200)
        row = self.read("show", pk)
        self.assertEqual((row["state"], row["reviewer"], row["request"]), ("failure", "lab", None))
        page = self.read("list", "--environment", "PRODUCTION", "--before", pk + 1)
        self.assertEqual([item["id"] for item in page["items"]], [pk])
        self.assertEqual(self.read("list", "--before", pk), {"items": [], "next": None})
        Grant.objects.filter(repo=self.repo_row, user__username="alex").delete()
        self.read("list", denied=True)
        self.read("show", pk, denied=True)

    def test_supersession(self):
        self.environment()
        earlier = self.deploy()
        later = self.deploy()
        self.assertEqual(self.read("show", earlier.pk)["state"], "inactive")
        self.assertEqual(self.read("show", later.pk)["state"], "success")

    def test_timeout_ledger_absence_and_administrator_rejection(self):
        request = self.exhaust(self.unresolved())
        pk = request.deployment_id
        row = self.read("show", pk)
        self.assertTrue(row["request"]["resolvable"])
        self.assertEqual([a["checks"] for a in row["request"]["attempts"]], [1, 1, 1, 0])
        self.assertEqual(self.resolve(pk, state="rejected", comment="\ufeff").status_code, 200)
        row = self.read("show", pk)
        self.assertEqual(row["request"]["resolution"]["comment"], "\ufeff")
        self.assertEqual(row["state"], "failure")
        self.assertEqual(
            [(s["source"], s["state"]) for s in row["statuses"][-3:]],
            [("server", "success"), ("receiver", "pending"), ("receiver", "failure")],
        )

    def test_interrupted_send_and_ledger_acceptance(self):
        self.post_environment(receiver="builds")
        pk = self.deploy().pk
        self.assertEqual(self.read("show", pk)["receiver_state"], "pending")
        with self.assertRaises(KeyboardInterrupt):
            self.send(KeyboardInterrupt())
        self.assertEqual(self.read("show", pk)["receiver_state"], "sending")
        self.send(query=[ACCEPTED])
        attempt = self.read("show", pk)["request"]["attempts"][0]
        self.assertEqual(
            (attempt["outcome"], attempt["check_outcome"]), ("interrupted", "accepted")
        )


class JobReports(DeploymentReads):
    workflow = DEPLOY

    def setUp(self):
        self.enterContext(patch.dict(grants.DEFAULT_REPO_POLICY_CEILING, {"deployments": "write"}))
        self.enterContext(patch.dict(grants.APPROVABLE_CEILING, {"deployments": "write"}))
        super().setUp()

    def test_job_reports_round_trip_independently_of_job_outcome(self):
        self.environment()
        attempt = self.start()
        job = self.claim()
        pk = ActionDeployment.objects.get(job=self.job(attempt)).pk
        repo = self.repo_row
        path = f"/_actions/api/v3/repos/{repo.owner.username}/{repo.name}/deployments/{pk}/statuses"
        states = ["error", "failure", "inactive", "in_progress", "queued", "pending", "success"]
        for state in states:
            response = self.client.post(
                path,
                json.dumps({"state": state, "description": "a\0\u202eb"}),
                content_type="application/json",
                HTTP_AUTHORIZATION=f"Bearer {job.github_token}",
            )
            self.assertEqual(response.status_code, 201, response.content)
        self.finish(job)
        row = self.read("show", pk)
        posted = [s for s in row["statuses"] if s["source"] == "job"]
        self.assertEqual([s["state"] for s in posted], states)
        self.assertEqual([s["description"] for s in posted], ["a\0\u202eb"] * len(states))
        self.assertEqual(row["statuses"][-1]["source"], "server")
