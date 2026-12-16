"""M7h1: the server side of secret delivery: named references, permits, approvals and forks."""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.db import connection

from hosting.actions import graph, scheduler, secret_store
from hosting.errors import Problem
from hosting.models import ActionAttempt, ActionEnvironmentGate, JobAttempt

from .test_actions_m7_environments import WORKFLOW_PATH
from .test_actions_m7_secrets import K1, SecretCase
from .test_reviews import key

REPO_TOKEN = "repo-token-value-91c3"
SHARED_REPO = "shared-repo-value-4d10"
SHARED_ENV = "shared-env-value-77ab"
ENV_ONLY = "env-only-value-2e95"
UNREAD = "unread-value-0c41"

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
    env:
      TOKEN: ${{ secrets.token }}
    steps:
      - name: Deploy with ${{ secrets.NAME_ONLY }}
        run: echo "${{ secrets['Shared'] }}" "${{ secrets.GITHUB_TOKEN }}" "${{ secrets.MISSING }}"
        env:
          EXTRA: ${{ format('{0}', secrets.ENV_ONLY) }}
  after:
    needs: deploy
    runs-on: ubuntu-latest
    steps:
      - run: echo after
"""


class SecretDeliveryCase(SecretCase):
    workflow = WORKFLOW

    def stored(self):
        """Repository secrets TOKEN, SHARED and UNREAD; environment secrets SHARED and ENV_ONLY."""
        self.ok(self.put("TOKEN", REPO_TOKEN, 0))
        self.ok(self.put("SHARED", SHARED_REPO, 0))
        self.ok(self.put("UNREAD", UNREAD, 0))

    def stored_env(self, version):
        version = self.ok(self.put_env("SHARED", SHARED_ENV, version))["version"]
        return self.ok(self.put_env("ENV_ONLY", ENV_ONLY, version))["version"]

    def claim(self, job_id):
        """Poll one job and ask for its permit; return (claimed, scope, permit response)."""
        scope = next(self.scopes)
        with self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertIsNotNone(claimed, f"{job_id} was not claimable")
            self.assertEqual(claimed["plan"]["job_id"], job_id)
            cid = claimed["claim_id"]
            permit = self.sup_post(
                self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
            )
        return claimed, scope, permit

    def finish(self, claimed, scope):
        with self.captureOnCommitCallbacks(execute=True):
            self.drive(self.token, claimed, scope)


class SecretDeliveryTests(SecretDeliveryCase):
    def test_a_permit_carries_only_the_secrets_its_job_names(self):
        self.stored()
        self.stored_env(self.environment())
        attempt = self.start()
        build = self.job(attempt, "build")
        self.assertNotIn("secrets", build.plan)

        claimed, scope, permit = self.claim("deploy")
        self.assertEqual(permit.status_code, 200, permit.content)
        # Names, not values, in the plan; GITHUB_TOKEN is the job token, so it is not stored.
        self.assertEqual(claimed["plan"]["secrets"], ["ENV_ONLY", "MISSING", "SHARED", "TOKEN"])
        grants = permit.json()["grants"]
        self.assertEqual(grants["secrets"], {"ENV_ONLY": ENV_ONLY, "SHARED": SHARED_ENV, "TOKEN": REPO_TOKEN})
        # A replayed permit carries them again, with fresh tokens.
        cid = claimed["claim_id"]
        replay = self.sup_post(self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"})
        self.assertEqual(replay.json()["grants"]["secrets"], grants["secrets"])
        self.finish(claimed, scope)

        claimed, scope, permit = self.claim("after")
        self.assertEqual(permit.json()["grants"]["secrets"], {})
        self.finish(claimed, scope)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "succeeded")
        dump = "\n".join(connection.connection.iterdump())
        for value in (REPO_TOKEN, SHARED_REPO, SHARED_ENV, ENV_ONLY, UNREAD):
            self.assertNotIn(value, dump)

    def test_a_broken_key_file_fails_only_the_jobs_that_read_secrets(self):
        self.stored()
        self.environment()
        self.write_keys("k1", {"k1": K1}, mode=0o644)
        # `build` names no secret, so start() launches and finishes it.
        attempt = self.start()
        claimed, _scope, permit = self.claim("deploy")
        self.assertEqual(permit.status_code, 409, permit.content)
        self.assertEqual(permit.json()["code"], "actions_permit_denied")
        deploy = self.job(attempt)
        self.assertEqual((deploy.status, deploy.reason), ("failed", "secrets_unavailable"))
        claim = JobAttempt.objects.get(claim_id=claimed["claim_id"])
        self.assertEqual((claim.status, claim.reason), ("cancelled", "secrets_unavailable"))
        self.assertEqual(ActionEnvironmentGate.objects.get(job=deploy).status, "approved")
        self.assertEqual(self.job(attempt, "after").status, "skipped")

    def test_a_secret_that_no_longer_decrypts_fails_the_job_before_launch(self):
        self.stored()
        self.environment()
        attempt = self.start()
        # The key that wrapped TOKEN left the file without a rewrap.
        self.write_keys("k2", {"k2": bytes(32)})
        _claimed, _scope, permit = self.claim("deploy")
        self.assertEqual(permit.status_code, 409, permit.content)
        self.assertEqual(self.job(attempt).reason, "secrets_unavailable")

    def test_rotating_a_named_repository_secret_after_approval_invalidates_it(self):
        self.stored()
        self.environment(reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        # A secret the job does not read leaves the approval intact.
        listed = {s["name"]: s["version"] for s in self.ok(self.owner.get(self.secrets_url))["items"]}
        self.ok(self.put("UNREAD", "changed", listed["UNREAD"]))
        gate = ActionEnvironmentGate.objects.get(job=self.job(attempt))
        self.assertIsNone(secret_store.environments.recheck(self.job(attempt), gate.release_at))
        self.ok(self.put("TOKEN", "rotated", listed["TOKEN"]))
        # The claim's recheck already sees the changed binding.
        self.nothing_claimable()
        self.assertEqual(
            (self.job(attempt).status, self.job(attempt).reason), ("failed", "environment_approval_invalidated")
        )

    def test_a_fork_run_receives_no_secrets(self):
        self.stored()
        job = SimpleNamespace(
            plan={"secrets": ["TOKEN"], "event_trust": "untrusted_fork"},
            pk=0,
            repo_id=self.repo_row.pk,
            attempt=SimpleNamespace(run=None),
        )
        self.assertEqual(secret_store.deliver(job), secret_store.Delivery({}))
        # The run's origin decides too, whatever the plan says.
        job.plan = {"secrets": ["TOKEN"]}
        with patch.object(secret_store.grants, "untrusted_run", return_value=True):
            self.assertEqual(secret_store.deliver(job), secret_store.Delivery({}))
        with patch.object(secret_store.grants, "untrusted_run", return_value=False):
            self.assertEqual(secret_store.deliver(job).values, {"TOKEN": REPO_TOKEN})


class SecretReferenceTests(SecretDeliveryCase):
    def dispatch_workflow(self, text):
        commit = self.commit_files({WORKFLOW_PATH: text}, "change workflow")
        policy = self.policy = self.approve(WORKFLOW_PATH, commit, version=self.policy["version"])
        with self.captureOnCommitCallbacks(execute=True):
            return self.dispatch(policy["id"], ref=commit)

    def test_only_named_reads_of_the_secrets_context_dispatch(self):
        for expression, code in (
            ("toJSON(secrets)", "actions_secrets_dynamic"),
            ("secrets[github.ref]", "actions_secrets_dynamic"),
            ("secrets.*", "actions_secrets_dynamic"),
        ):
            with self.subTest(expression=expression):
                text = WORKFLOW.replace("${{ secrets.token }}", "${{ %s }}" % expression)
                resp = self.dispatch_workflow(text)
                self.assertEqual(resp.status_code, 400, resp.content)
                self.assertIn(code, json.dumps(resp.json()))
        # Review round 1 (Sol, at 71dc74e): continue-on-error is a template field too.
        text = WORKFLOW.replace("      - run: echo build", "      - run: echo build\n        continue-on-error: ${{ toJSON(secrets) != '' }}")
        resp = self.dispatch_workflow(text)
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("actions_secrets_dynamic", json.dumps(resp.json()))
        self.assertFalse(ActionAttempt.objects.exists())

    def test_a_secret_read_only_by_continue_on_error_is_delivered(self):
        self.stored()
        self.environment()
        text = WORKFLOW.replace("      - run: echo build", "      - run: exit 1\n        continue-on-error: ${{ secrets.Token != '' }}")
        resp = self.dispatch_workflow(text)
        self.assertEqual(resp.status_code, 200, resp.content)
        claimed, scope, permit = self.claim("build")
        self.assertEqual(permit.status_code, 200, permit.content)
        self.assertEqual(claimed["plan"]["secrets"], ["TOKEN"])
        self.assertEqual(permit.json()["grants"]["secrets"], {"TOKEN": REPO_TOKEN})

    def claim_any(self):
        """Poll one job of any id and ask for its permit; return (job id, claimed, scope, permit)."""
        scope = next(self.scopes)
        with self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertIsNotNone(claimed, "no job was claimable")
            cid = claimed["claim_id"]
            permit = self.sup_post(
                self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
            )
        self.assertEqual(permit.status_code, 200, permit.content)
        return claimed["plan"]["job_id"], claimed, scope, permit

    def dispatch_files(self, files, message):
        commit = self.commit_files(files, message)
        self.policy = self.approve(WORKFLOW_PATH, commit, version=self.policy["version"])
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_a_called_workflow_reads_only_the_secrets_its_caller_passes(self):
        """M7h3: no `secrets:` passes none, `inherit` passes the caller's, a mapping renames."""
        self.stored()
        called = (
            "name: Reusable\non:\n  workflow_call:\n    secrets:\n      token:\n        required: false\n"
            "jobs:\n  inner:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo \"${{ secrets.TOKEN }}\" \"${{ secrets.UNREAD }}\"\n"
        )
        cases = (
            ("", {}, {}),
            ("    secrets: inherit\n", {"TOKEN": "TOKEN", "UNREAD": "UNREAD"}, {"TOKEN": REPO_TOKEN, "UNREAD": UNREAD}),
            ("    secrets:\n      Token: ${{ secrets.shared }}\n", {"TOKEN": "SHARED"}, {"TOKEN": SHARED_REPO}),
        )
        for passed, sources, delivered in cases:
            with self.subTest(passed=passed):
                caller = (
                    "name: Call\non:\n  workflow_dispatch:\njobs:\n  call:\n"
                    f"    uses: ./.github/workflows/reusable.yml\n{passed}"
                )
                self.dispatch_files({WORKFLOW_PATH: caller, ".github/workflows/reusable.yml": called}, "call")
                claimed, scope, permit = self.claim("inner")
                self.assertEqual(permit.status_code, 200, permit.content)
                self.assertEqual(claimed["plan"]["secrets"], ["TOKEN", "UNREAD"])
                self.assertEqual(claimed["plan"]["secret_sources"], sources)
                self.assertEqual(permit.json()["grants"]["secrets"], delivered)
                self.finish(claimed, scope)

    def test_nested_calls_resolve_secrets_through_each_caller(self):
        self.stored()
        caller = (
            "name: Call\non:\n  workflow_dispatch:\njobs:\n  call:\n    uses: ./.github/workflows/mid.yml\n"
            "    secrets:\n      MID_KEY: ${{ secrets.SHARED }}\n"
        )
        mid = (
            "name: Mid\non:\n  workflow_call:\n    secrets:\n      mid_key:\n        required: true\njobs:\n"
            "  mapped:\n    uses: ./.github/workflows/inner.yml\n"
            "    secrets:\n      INNER: ${{ secrets.mid_key }}\n      LOST: ${{ secrets.TOKEN }}\n"
            "  inherited:\n    uses: ./.github/workflows/inherit.yml\n    secrets: inherit\n"
        )
        inner = (
            "name: Inner\non:\n  workflow_call:\n    secrets:\n      INNER:\n      LOST:\njobs:\n"
            "  leaf:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo \"${{ secrets.INNER }}${{ secrets.LOST }}\"\n"
        )
        inherit = (
            "name: Inherit\non: workflow_call\njobs:\n"
            "  heir:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo \"${{ secrets.MID_KEY }}${{ secrets.TOKEN }}\"\n"
        )
        self.dispatch_files(
            {
                WORKFLOW_PATH: caller,
                ".github/workflows/mid.yml": mid,
                ".github/workflows/inner.yml": inner,
                ".github/workflows/inherit.yml": inherit,
            },
            "nested",
        )
        expected = {
            "leaf": ({"INNER": "SHARED"}, {"INNER": SHARED_REPO}),
            "heir": ({"MID_KEY": "SHARED"}, {"MID_KEY": SHARED_REPO}),
        }
        seen = {}
        for _ in expected:
            job_id, claimed, scope, permit = self.claim_any()
            seen[job_id] = (claimed["plan"]["secret_sources"], permit.json()["grants"]["secrets"])
            self.finish(claimed, scope)
        self.assertEqual(seen, expected)

    def test_passed_secret_scopes_are_resolved_strictly(self):
        scope = graph._call_secret_scope
        self.assertIsNone(scope("inherit", None, "c"))
        self.assertEqual(scope("inherit", {"A": "B"}, "c"), {"A": "B"})
        self.assertEqual(scope(None, None, "c"), {})
        self.assertEqual(scope({"x": "y"}, None, "c"), {"X": "Y"})
        self.assertEqual(scope({"X": "A", "Z": "MISSING"}, {"A": "REPO_A"}, "c"), {"X": "REPO_A"})
        for passed in ({"X": "GITHUB_TOKEN"}, {"X": "a.b"}, {"X": 3}, ["X"], "all", {f"N{i}": "A" for i in range(201)}):
            with self.subTest(passed=passed), self.assertRaises(Problem) as refused:
                scope(passed, None, "c")
            self.assertEqual(refused.exception.code, "actions_call_invalid")

    def test_a_called_job_given_no_secrets_reads_none_on_any_rerun(self):
        """Review round 2 (Sol, at 5a91335): reruns reuse stored plans, so delivery reads the
        stored sources and never falls back to the caller's repository."""
        self.stored()
        caller = "name: Call\non:\n  workflow_dispatch:\njobs:\n  call:\n    uses: ./.github/workflows/reusable.yml\n"
        called = (
            "name: Reusable\non:\n  workflow_call:\njobs:\n  inner:\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo \"${{ secrets.TOKEN }}\"\n"
        )
        self.dispatch_files({WORKFLOW_PATH: caller, ".github/workflows/reusable.yml": called}, "call")

        def run_inner():
            claimed, scope, permit = self.claim("inner")
            self.assertEqual(permit.status_code, 200, permit.content)
            self.assertEqual(claimed["plan"]["secrets"], ["TOKEN"])
            self.assertEqual(permit.json()["grants"]["secrets"], {})
            with self.captureOnCommitCallbacks(execute=True):
                self.drive(self.token, claimed, scope, exit_code=1)

        run_inner()
        run_id = ActionAttempt.objects.get().run_id
        for body in ({"failed": True}, {"jobs": ["call/inner"]}, {}):
            with self.subTest(rerun=body), self.captureOnCommitCallbacks(execute=True):
                rerun = self.owner.post(
                    f"{self.actions_url}/runs/{run_id}/rerun",
                    json.dumps({"request_id": key(), **body}),
                    content_type="application/json",
                )
            self.assertEqual(rerun.status_code, 200, rerun.content)
            run_inner()
        self.assertEqual(ActionAttempt.objects.filter(run_id=run_id).count(), 4)

    def test_secrets_in_a_condition_are_refused(self):
        # GitHub's parser refuses them at approval; the plan builder refuses them as well.
        text = WORKFLOW.replace("      - name: Deploy", "      - if: secrets.TOKEN != ''\n        name: Deploy")
        commit = self.commit_files({WORKFLOW_PATH: text}, "condition")
        resp = self.owner.post(
            self.actions_url + "/approve",
            json.dumps({"path": WORKFLOW_PATH, "ref": commit, "version": str(self.policy["version"]), "request_id": key()}),
            content_type="application/json",
        )
        self.error(resp, 400, "actions_invalid")
        jp = {"id": "j", "if_expr": "secrets.X != ''"}
        with self.assertRaises(Problem) as refused:
            scheduler._secret_names(jp, [])
        self.assertEqual(refused.exception.code, "actions_secrets_condition")

    def test_event_data_is_not_scanned_for_references(self):
        jp = {"id": "j", "env": {"A": "${{ github.event.inputs.x }}"}, "outputs": {"o": "${{ secrets.OUT }}"}}
        steps = [{"run": "echo", "name": "n", "working_directory": "", "env": {}, "with_inputs": {"i": "${{ secrets.IN }}"}}]
        self.assertEqual(scheduler._secret_names(jp, steps), ["IN", "OUT"])
