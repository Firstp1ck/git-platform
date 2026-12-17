"""Exercise gp against real review gates without launching a deployment job."""

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from django.test import Client

from hosting.access import digest
from hosting.models import ActionDeployment, ActionEnvironmentGate, Audit, Grant, Issuance, Token

from . import test_actions_m7_environments as gates
from .test_actions_cli_contract import EXAMPLES, ROOT, shape
from .test_actions_m7_deployments import NO_DEPLOYMENT
from .test_reviews import key


class ReviewCase(gates.EnvironmentRunCase):
    def command(self, actor, verb="pending", *options, code=0, lose=False):
        with patch.object(sys, "path", [str(ROOT / "cli"), *sys.path]):
            import gp

        token = actor.defaults["HTTP_AUTHORIZATION"].split()[1]
        argv = [
            "--json",
            "actions",
            "deployment",
            verb,
            str(self.repo_row.pk),
            str(self.attempt.run_id),
            *options,
        ]

        def exchange(origin, credential, path, body, action, **kwargs):
            self.assertTrue(credential == token)
            self.assertEqual(path, self.pending_url(self.attempt))
            if verb == "pending":
                self.assertIsNone(body)
                response = actor.get(path)
            else:
                with self.captureOnCommitCallbacks(execute=True):
                    response = actor.post(path, body, content_type="application/json")
                if lose:
                    self.assertEqual(response.status_code, 200, response.content)
                    raise ConnectionResetError
            return response.status_code, response.json()

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(
                os.environ, {"HOME": str(self.root), "GIT_PLATFORM_TOKEN": token}, clear=True
            ),
            patch.object(gp, "exchange", side_effect=exchange) as request,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = gp.main(argv)
        request.assert_called_once()
        self.assertEqual(result, code, err.getvalue())
        if code:
            self.assertFalse(out.getvalue())
            return json.loads(err.getvalue().splitlines()[-1])
        return json.loads(out.getvalue())


def selection(*items):
    args = ["--environment", "Production", "--confirm"]
    for item in items:
        args.extend(["--gate", str(item["id"])])
    return args


class ReviewCommands(ReviewCase):
    workflow = NO_DEPLOYMENT

    def test_timer_self_review_and_replay_authority(self):
        sam = gates.add_user("sam", "reader")
        version = self.environment(reviewers="sam,alex", wait_timer="5")
        self.attempt = self.start()
        self.assertFalse(ActionDeployment.objects.exists())
        item = self.command(sam)["items"][0]
        self.assertTrue(item["current_user_can_approve"])
        self.assertFalse(self.command(self.member)["items"][0]["current_user_can_approve"])
        args = [*selection(item), "--comment", "  checked\n"]
        refused = self.command(self.member, "approve", *args, code=1)
        self.assertEqual(refused["code"], "actions_self_review")
        self.assertEqual(self.command(self.owner, "approve", *args, code=1)["status"], 403)
        lost = self.command(sam, "approve", *args, code=3, lose=True)
        retry = [*args, "--request-id", lost["request_id"]]
        first = self.command(sam, "approve", *retry)
        self.assertEqual(first["items"][0]["status"], "approved")
        gate = ActionEnvironmentGate.objects.get()
        self.assertEqual((gate.comment, gate.decided_by.username), ("  checked\n", "sam"))
        self.assertGreater(gate.release_at, gate.decided_at)
        self.assertEqual(self.job(self.attempt).reason, "environment_pending")
        self.assertEqual(self.command(sam)["items"], [])
        self.environment(version, reviewers="lab")
        self.assertEqual(self.command(sam, "approve", *retry), first)
        self.assertEqual(Audit.objects.filter(action="Approve Actions deployment").count(), 1)
        Grant.objects.filter(user__username="sam").delete()
        self.assertEqual(self.command(sam, code=1)["status"], 404)
        denied = self.command(sam, "approve", *retry, code=1)
        self.assertEqual(denied["status"], 404)
        self.assertIn("--request-id " + lost["request_id"], denied["detail"])

    def test_expiry_and_read_only_token(self):
        self.environment(reviewers="lab")
        self.attempt = self.start()
        value = "r" * 43
        user = self.repo_row.owner
        Token.objects.create(
            user=user,
            repo=self.repo_row,
            scope="read",
            digest=digest(value),
            issuance=Issuance.objects.create(user=user, identifier=key()),
        )
        reader = Client(HTTP_HOST="127.0.0.1:8000", HTTP_AUTHORIZATION="Bearer " + value)
        args = selection(*self.command(reader)["items"])
        self.assertEqual(self.command(reader, "reject", *args, code=1)["status"], 403)
        gate = ActionEnvironmentGate.objects.get()
        with patch("hosting.actions.environments.timezone.now", return_value=gate.expires_at):
            self.assertFalse(self.command(self.owner)["items"][0]["current_user_can_approve"])
            result = self.command(self.owner, "approve", *args)
        self.assertEqual(result["items"][0]["status"], "expired")
        self.assertEqual(self.job(self.attempt).reason, "environment_approval_expired")


class MatrixReviews(ReviewCase):
    workflow = gates.EnvironmentMatrixTests.workflow

    def test_exact_gate_selection_and_historical_receipt_after_rerun(self):
        self.environment(reviewers="lab")
        self.attempt = self.start()
        pending = self.command(self.owner)
        self.assertEqual(shape(pending), shape(EXAMPLES["review_cli_pending"]))
        a, b = pending["items"]
        missing = self.command(self.owner, "reject", *selection(a), code=1)
        self.assertEqual(missing["code"], "actions_deployments_changed")
        self.assertEqual(self.command(self.owner), pending)
        args = [*selection(b, a), "--request-id", key()]
        receipt = self.command(self.owner, "reject", *args)
        self.assertEqual(shape(receipt), shape(EXAMPLES["review_cli_rejected"]))
        self.assertEqual([r["status"] for r in receipt["items"]], ["rejected", "cancelled"])
        conflict = self.command(self.owner, "reject", *selection(a, b), *args[-2:], code=1)
        self.assertEqual(conflict["code"], "request_id_conflict")
        self.assertEqual(self.rerun(self.attempt, client=self.member).status_code, 200)
        self.run_job("build")
        current = self.command(self.owner)
        self.assertEqual(current["attempt"], 2)
        self.assertEqual(len(current["items"]), 2)
        stale = self.command(self.owner, "approve", *selection(a, b), code=1)
        self.assertEqual(stale["code"], "actions_deployments_changed")
        self.assertEqual(self.command(self.owner, "reject", *args), receipt)
        self.assertEqual(self.command(self.owner), current)
