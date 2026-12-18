"""Run gp against Django's environment endpoints with a disposable destination file."""

import io
import json
import os
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from django.test import Client

from hosting.access import digest
from hosting.models import Audit, Issuance, Token

from .test_actions_cli_contract import ROOT
from .test_actions_m7_deployment_requests import ReceiverCase
from .test_actions_m7_environments import add_user
from .test_reviews import key

OPEN = ["--wait-timer", "0", "--branch-policy", "all", "--no-reviewers"]
SELECTED = [
    "--wait-timer",
    "17",
    "--branch-policy",
    "selected",
    "--pattern",
    "tag:v*",
    "--pattern",
    "branch:main",
    "--reviewer",
    "lab",
    "--reviewer",
    "alex",
    "--receiver",
    "builds",
]


class EnvironmentCommands(ReceiverCase):
    def command(self, verb, *options, name="Production", actor=None, code=0, lose=False):
        with patch.object(sys, "path", [str(ROOT / "cli"), *sys.path]):
            import gp
            import gp_http

        actor = actor or self.owner
        token = actor.defaults["HTTP_AUTHORIZATION"].split()[1]
        argv = ["--json", "actions", "environment", verb, str(self.repo["id"])]
        if verb != "list":
            argv.append(name)
        if verb in ("set", "delete"):
            argv.extend(["--confirm", "--version", *options])

        def exchange(origin, credential, path, body, action, **kwargs):
            self.assertTrue(credential == token)
            if body is None:
                response = actor.get(path)
            else:
                response = actor.post(path, body, content_type="application/json")
                if lose:
                    self.assertEqual(response.status_code, 200)
                    raise ConnectionResetError
            return response.status_code, response.json()

        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(
                os.environ,
                {
                    "GIT_PLATFORM_TOKEN": token,
                    "GIT_PLATFORM_DESTINATIONS": str(self.config),
                    "HOME": str(self.root),
                },
                clear=True,
            ),
            patch.object(gp_http, "exchange", exchange),
            patch.object(gp, "exchange", side_effect=exchange) as request,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = gp.main(argv)
        self.assertEqual(result, code, err.getvalue())
        request.assert_called_once()
        if code:
            self.assertFalse(out.getvalue())
            return json.loads(err.getvalue().splitlines()[-1])
        return json.loads(out.getvalue())

    def test_receivers_and_replay_after_recreation(self):
        lost = self.command("set", "0", *SELECTED, lose=True, code=3)
        retry = ["0", *SELECTED, "--request-id", lost["request_id"]]
        first = self.command("set", *retry)
        self.assertEqual(first, {"name": "Production", "version": 1})
        row = self.command("show", name="production", actor=self.member)
        self.assertEqual(row["reviewers"], ["alex", "lab"])
        self.assertEqual(row["patterns"], ["branch:main", "tag:v*"])
        self.assertEqual(row["receiver"], "builds")
        self.assertEqual(self.command("list", actor=self.member), {"items": [row]})
        for args, name in ((retry, "production"), (["0", *OPEN, *retry[-2:]], "Production")):
            error = self.command("set", *args, name=name, code=1)
            self.assertEqual(error["code"], "request_id_conflict")

        pinned = self.env().receiver_revision
        self.configure(dict(self.target, generation=3, path="/another"))
        self.command("set", "0", *OPEN, name="Other")
        updated = self.command("set", "1", *OPEN, name="PRODUCTION")
        self.assertEqual(updated, {"name": "Production", "version": 3})
        self.assertEqual(self.env().receiver_revision, pinned)
        self.assertEqual(self.env().receiver_generation, 2)
        stale = self.command("set", "1", *OPEN, code=1)
        self.assertEqual(stale["code"], "actions_environment_conflict")
        self.command("set", "3", *OPEN, "--receiver", "builds")
        self.assertEqual(self.env().receiver_generation, 3)
        self.assertNotEqual(self.env().receiver_revision, pinned)
        self.command("set", "4", *OPEN, "--clear-receiver")
        row = self.env()
        self.assertEqual(
            (row.receiver, row.receiver_generation, row.receiver_revision), (None,) * 3
        )

        remove = ["5", "--request-id", key()]
        deleted = self.command("delete", *remove)
        self.assertEqual(deleted, {"name": "Production", "deleted": True})
        self.assertEqual(self.command("show", code=1)["status"], 404)
        current = self.command("set", "0", *OPEN, name="PRODUCTION")
        self.assertEqual(self.command("delete", *remove), deleted)
        self.assertEqual(self.command("set", *retry), first)
        self.assertEqual(self.command("show")["version"], current["version"])
        self.assertEqual(Audit.objects.filter(action="Delete Actions environment").count(), 1)

    def test_rule_change_fails_a_waiting_job(self):
        self.command("set", "0", "--reviewer", "lab", *OPEN[:-1])
        attempt = self.start()
        self.assertEqual(self.job(attempt).status, "waiting")
        self.command("set", "1", *OPEN)
        job = self.job(attempt)
        self.assertEqual((job.status, job.reason), ("failed", "environment_approval_invalidated"))

    def test_membership_and_restricted_credentials(self):
        self.command("set", "0", *OPEN)
        self.assertEqual(self.command("list", actor=add_user("sam"), code=1)["status"], 404)
        self.assertEqual(self.command("set", "1", *OPEN, actor=self.member, code=1)["status"], 403)
        for scope in ("read", "write"):
            value = "a" * 42 + scope[0]
            user = self.repo_row.owner
            Token.objects.create(
                user=user,
                repo=self.repo_row,
                scope=scope,
                digest=digest(value),
                issuance=Issuance.objects.create(user=user, identifier=key()),
            )
            actor = Client(HTTP_HOST="127.0.0.1:8000", HTTP_AUTHORIZATION="Bearer " + value)
            self.assertEqual(self.command("delete", "1", actor=actor, code=1)["status"], 403)
        self.assertEqual(self.env().version, 1)
