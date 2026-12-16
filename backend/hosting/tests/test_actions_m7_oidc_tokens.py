"""M7i2: jobs granted `id-token: write` request identity tokens; other jobs and forks cannot."""

import json
import os
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, override_settings

from hosting.actions import grants, oidc
from hosting.models import ActionAttempt, ActionGrant, ActionJob, Audit

from .test_actions_m7_environments import WORKFLOW_PATH, EnvironmentRunCase
from .test_actions_m7_oidc import verify
from .test_actions_m7_secret_executor import _FakeClient, executor
from .test_reviews import key

ORIGIN = "https://git.example"
HOST = "git.example"
TOKEN_PATH = "/_actions/runtime/idtoken"

WORKFLOW = """name: Identity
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
    permissions:
      id-token: write
      contents: read
    runs-on: ubuntu-latest
    steps:
      - run: echo deploy
"""


class ApprovalCeilingTests(SimpleTestCase):
    def test_approval_grants_id_token_write_only_when_asked(self):
        self.assertEqual(grants.approval_ceiling(None, [None]), {"contents": "read"})
        self.assertEqual(
            grants.approval_ceiling(None, [{"id-token": "write", "contents": "read"}, None]),
            {"contents": "read", "id-token": "write"},
        )
        # write-all asks for every scope at write; only id-token keeps it.
        ceiling = grants.approval_ceiling("write-all", [None])
        self.assertEqual(ceiling["id-token"], "write")
        self.assertEqual({s for s, level in ceiling.items() if level == "write"}, {"id-token"})


class OidcTokenCase(EnvironmentRunCase):
    workflow = WORKFLOW

    def setUp(self):
        super().setUp()
        key_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(ACTIONS_OIDC_KEYS=str(key_dir / "oidc-keys.json")))
        call_command("actions_oidc", "add", "k1", stdout=StringIO())

    def claim(self, job_id):
        """Poll one job and ask for its permit; return (claimed, scope, permit grants)."""
        scope = next(self.scopes)
        with self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertIsNotNone(claimed, f"{job_id} was not claimable")
            self.assertEqual(claimed["plan"]["job_id"], job_id)
            cid = claimed["claim_id"]
            permit = self.sup_post(
                self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
            )
        self.assertEqual(permit.status_code, 200, permit.content)
        return claimed, scope, permit.json()["grants"]

    def request_token(self, bearer, audience=None, **settings_):
        params = {"api-version": "2.0"}
        if audience is not None:
            params["audience"] = audience
        headers = {"HTTP_AUTHORIZATION": f"Bearer {bearer}"} if bearer else {}
        with override_settings(HTTPS_ORIGIN=ORIGIN, ALLOWED_HOSTS=[HOST, "testserver"], **settings_):
            return self.client.get(TOKEN_PATH, params, HTTP_HOST=HOST, **headers)

    def claims(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(set(response.json()), {"value"})
        return verify(response.json()["value"], oidc.jwks(oidc.load_keys()))


class OidcTokenTests(OidcTokenCase):
    def test_a_job_granted_id_token_write_mints_verifiable_tokens(self):
        self.environment()
        attempt = self.start()
        build = self.job(attempt, "build")
        self.assertFalse(ActionGrant.objects.filter(job=build, kind="oidc").exists())

        claimed, scope, issued = self.claim("deploy")
        self.assertEqual(claimed["plan"]["permissions"]["id-token"], "write")
        bearer = issued["oidc_token"]
        self.assertTrue(bearer.startswith("gpact_oidc_"))
        deploy = self.job(attempt)
        repo = deploy.attempt.run.repo
        slug = f"{repo.owner.username}/{repo.name}"

        claims = self.claims(self.request_token(bearer))
        self.assertEqual(claims["iss"], f"{ORIGIN}/_actions/oidc")
        self.assertEqual(claims["aud"], f"{ORIGIN}/{repo.owner.username}")
        self.assertEqual(claims["sub"], f"repo:{slug}:environment:production")
        self.assertEqual(claims["environment"], "production")
        self.assertEqual((claims["repository"], claims["repository_id"]), (slug, str(repo.pk)))
        self.assertEqual(claims["repository_owner_id"], str(repo.owner_id))
        self.assertEqual(claims["run_id"], str(attempt.run_id))
        self.assertEqual(claims["run_attempt"], "1")
        self.assertEqual(claims["sha"], attempt.run.source_commit)
        self.assertEqual(claims["workflow_ref"], claims["job_workflow_ref"])
        self.assertTrue(claims["workflow_ref"].startswith(f"{slug}/{WORKFLOW_PATH}@"))
        self.assertEqual(claims["exp"] - claims["iat"], oidc.TOKEN_SECONDS)
        self.assertEqual(claims["runner_environment"], "self-hosted")
        self.assertEqual(set(claims) - set(oidc.CLAIMS_SUPPORTED), set())
        again = self.claims(self.request_token(bearer))
        self.assertNotEqual(again["jti"], claims["jti"])

        allowed = frozenset({"sts.example"})
        self.assertEqual(
            self.claims(self.request_token(bearer, "sts.example", ACTIONS_OIDC_AUDIENCES=allowed))["aud"],
            "sts.example",
        )
        for audience in ("other.example", "x" * 300):
            resp = self.request_token(bearer, audience, ACTIONS_OIDC_AUDIENCES=allowed)
            self.assertEqual((resp.status_code, resp.json()["code"]), (403, "actions_oidc_audience"))

        self.assertEqual(self.request_token(None).status_code, 401)
        self.assertEqual(self.request_token(issued["github_token"]).status_code, 403)
        self.assertEqual(self.client.post(TOKEN_PATH, HTTP_AUTHORIZATION=f"Bearer {bearer}").status_code, 405)

        # Each issued token is audited by job, token ID and audience, never by value.
        subjects = list(Audit.objects.filter(action="actions.oidc_token").values_list("subject", flat=True))
        self.assertEqual(len(subjects), 3)
        self.assertIn(f"{deploy.pk}:{claims['jti']}:{claims['aud']}", subjects)
        self.assertNotIn(bearer, "\n".join(connection.connection.iterdump()))

        ActionGrant.objects.filter(job=deploy, kind="oidc").update(request_count=grants.OIDC_TOKENS_PER_GRANT)
        resp = self.request_token(bearer)
        self.assertEqual((resp.status_code, resp.json()["code"]), (403, "actions_oidc_limit"))

        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.token, claimed, scope)
        self.assertEqual(self.job(attempt).status, "succeeded")
        self.assertIn(self.request_token(bearer).status_code, (401, 403))

    def test_without_keys_or_an_origin_no_token_is_issued(self):
        self.environment()
        self.start()
        claimed, scope, issued = self.claim("deploy")
        bearer = issued["oidc_token"]
        with override_settings(ACTIONS_OIDC_KEYS=""):
            resp = self.request_token(bearer)
        self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_unconfigured"), resp.content)
        with override_settings(HTTPS_ORIGIN=None, ALLOWED_HOSTS=[HOST]):
            resp = self.client.get(TOKEN_PATH, HTTP_HOST=HOST, HTTP_AUTHORIZATION=f"Bearer {bearer}")
        self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_unconfigured"), resp.content)
        self.assertFalse(Audit.objects.filter(action="actions.oidc_token").exists())
        # A refusal for configuration does not spend the job's allowance.
        self.assertEqual(ActionGrant.objects.get(kind="oidc").request_count, 0)

    def test_a_called_job_names_its_own_workflow_file(self):
        caller = (
            "name: Call\non:\n  workflow_dispatch:\npermissions:\n  id-token: write\n  contents: read\n"
            "jobs:\n  call:\n    uses: ./.github/workflows/reusable.yml\n"
        )
        called = (
            "name: Reusable\non:\n  workflow_call:\njobs:\n  inner:\n    runs-on: ubuntu-latest\n"
            "    permissions:\n      id-token: write\n      contents: read\n"
            "    steps:\n      - run: echo inner\n"
        )
        commit = self.commit_files(
            {WORKFLOW_PATH: caller, ".github/workflows/reusable.yml": called}, "call a reusable workflow"
        )
        policy = self.approve(WORKFLOW_PATH, commit, version=self.policy["version"])
        self.assertEqual(policy["max_permissions"].get("id-token"), "write")
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(policy["id"], ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt = ActionAttempt.objects.get(run_id=resp.json()["id"])
        _claimed, _scope, issued = self.claim("inner")
        job = ActionJob.objects.get(attempt=attempt, job_id="call/inner")
        self.assertEqual(job.plan["workflow_file"], ".github/workflows/reusable.yml")
        claims = self.claims(self.request_token(issued["oidc_token"]))
        repo = attempt.run.repo
        slug = f"{repo.owner.username}/{repo.name}"
        self.assertTrue(claims["workflow_ref"].startswith(f"{slug}/{WORKFLOW_PATH}@"))
        self.assertTrue(claims["job_workflow_ref"].startswith(f"{slug}/.github/workflows/reusable.yml@"))
        self.assertEqual(claims["sub"], f"repo:{slug}:ref:{claims['ref']}")
        self.assertNotIn("environment", claims)


class _OriginClient(_FakeClient):
    base_url = "http://control.test"


class OidcExecutorTests(SimpleTestCase):
    """A live confined job: requires bwrap and a systemd user session, like the M2 confinement tests."""

    def run_job(self, grant_info, script):
        plan = {
            "limits": {"vcpus": 1, "memory_mib": 256, "pids_max": 64, "scratch_mib": 8, "egress_policy": "deny"},
            "env": {"ACTIONS_ID_TOKEN_REQUEST_URL": "http://job-env.test"},
            "steps": [
                {
                    "ordinal": 1,
                    "id": "s1",
                    "name": "identity",
                    "env": {"ACTIONS_ID_TOKEN_REQUEST_TOKEN": "from-step"},
                    "run": script,
                }
            ],
            "repository": "owner/repo",
            "job_id": "deploy",
        }
        client = _OriginClient(grant_info)
        with tempfile.TemporaryDirectory() as scratch:
            os.chmod(scratch, 0o700)
            executor.execute_claimed_job(
                client,
                claim_info={"claim_id": f"claim-m7i2-{key()}", "job_digest": "d" * 64, "plan": plan},
                machine_id="machine-m7i2",
                scope_id=f"scope-m7i2-{key()}",
                scratch_root=scratch,
            )
        return client

    def test_the_request_url_and_masked_bearer_reach_steps_only_with_a_grant(self):
        bearer = "gpact_oidc_example_bearer_0123456789abcdef"
        client = self.run_job(
            {"github_token": "ghs_job_token_77", "oidc_token": bearer},
            'echo "url=$ACTIONS_ID_TOKEN_REQUEST_URL"\necho "tok=$ACTIONS_ID_TOKEN_REQUEST_TOKEN"\n',
        )
        ends = [payload for kind, payload in client.observed if kind == "step_end"]
        self.assertEqual(ends[0]["exit_code"], 0, ends)
        self.assertIn("url=http://control.test/_actions/runtime/idtoken?api-version=2.0", ends[0]["log"])
        self.assertIn("tok=***", ends[0]["log"])
        self.assertNotIn(bearer, json.dumps(client.observed))

        client = self.run_job(
            {"github_token": "ghs_job_token_77"},
            'echo "url=[$ACTIONS_ID_TOKEN_REQUEST_URL]"\necho "tok=[$ACTIONS_ID_TOKEN_REQUEST_TOKEN]"\n',
        )
        ends = [payload for kind, payload in client.observed if kind == "step_end"]
        self.assertEqual(ends[0]["exit_code"], 0, ends)
        # Without a grant the job's own env value stays, but no request token is set.
        self.assertIn("tok=[]", ends[0]["log"])
        self.assertNotIn("/_actions/runtime/idtoken", ends[0]["log"])
