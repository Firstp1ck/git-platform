"""Member reads of the declared graph, independent of materialized job rows."""

from django.contrib.auth.models import User
from django.test import SimpleTestCase, override_settings

from hosting.actions import run_graph
from hosting.errors import Unavailable
from hosting.models import (
    ActionAttempt,
    ActionAttemptGraph,
    ActionCallInstance,
    ActionJob,
    ActionJobOutput,
    ActionRun,
    ActionStep,
)

from . import test_actions_m5 as m5
from . import test_actions_m5_calls as calls
from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_landing import LandingCase


def history():
    return [
        list(model.objects.order_by("pk").values())
        for model in (
            ActionRun,
            ActionAttempt,
            ActionAttemptGraph,
            ActionCallInstance,
            ActionJob,
            ActionJobOutput,
            ActionStep,
        )
    ]


@override_settings(ACTIONS_ENABLED=True)
class RunGraphTests(m5.M5Helpers, LandingCase):
    def check_graph(self, run_id, attempt_id, number, nodes):
        before = history()
        response = self.member.get(f"{self.actions_url}/runs/{run_id}/graph")
        self.assertEqual(response.status_code, 200, response.content[:300])
        self.assertEqual(
            response.json(),
            {"run_id": run_id, "attempt_id": attempt_id, "attempt_number": number, "nodes": nodes},
        )
        self.assertEqual(history(), before)

    def test_nested_calls_before_any_call_runs(self):
        path = ".github/workflows/main.yml"
        commit = self.commit_files(
            {
                path: calls.MAIN,
                ".github/workflows/build.yml": calls.BUILD,
                ".github/workflows/leaf.yml": calls.LEAF,
            }
        )
        policy = self.approve(path, commit)
        self.enroll()
        result = self.dispatch(policy["id"], ref=commit)
        self.assertEqual(result.status_code, 200, result.content)
        attempt = ActionAttempt.objects.get(run_id=result.json()["id"])
        self.assertEqual([row.job_id for row in self.rows(attempt)], ["prep"])
        self.check_graph(
            attempt.run_id,
            attempt.pk,
            1,
            [
                {"key": "build", "kind": "call", "parent": None, "needs": ["prep"]},
                {"key": "build/check", "kind": "job", "parent": "build", "needs": []},
                {"key": "build/inner", "kind": "call", "parent": "build", "needs": ["build/check"]},
                {"key": "build/inner/tagger", "kind": "job", "parent": "build/inner", "needs": []},
                {"key": "deploy", "kind": "job", "parent": None, "needs": ["build"]},
                {"key": "prep", "kind": "job", "parent": None, "needs": []},
            ],
        )

    def test_matrix_expansion_and_rerun(self):
        attempt, token = self.start(m5.GRAPH_WORKFLOW)
        nodes = [
            {"key": "build", "kind": "job", "parent": None, "needs": []},
            {"key": "deploy", "kind": "job", "parent": None, "needs": ["test"]},
            {"key": "report", "kind": "job", "parent": None, "needs": ["test"]},
            {"key": "test", "kind": "job", "parent": None, "needs": ["build"]},
        ]
        self.assertEqual([row.job_id for row in self.rows(attempt)], ["build"])
        self.check_graph(attempt.run_id, attempt.pk, 1, nodes)
        self.drive(token, self.poll(token, "build"), "build", job_outputs={"flavours": '["a","b"]'})
        self.assertEqual(len(self.rows(attempt, "test")), 2)
        self.check_graph(attempt.run_id, attempt.pk, 1, nodes)
        self.drive(token, self.poll(token, "test"), "test", exit_code=1)
        self.drive(token, self.poll(token, "report"), "report")
        self.write(f"{self.actions_url}/runs/{attempt.run_id}/rerun", failed=True)
        latest = attempt.run.attempts.get(attempt_number=2)
        self.check_graph(attempt.run_id, latest.pk, 2, nodes)

    def test_no_attempt_and_no_fallback_to_previous_graph(self):
        attempt, _ = self.start(m5.GRAPH_WORKFLOW)
        run = ActionRun.objects.create(
            repo=self.repo_row,
            number=2,
            event_key="empty",
            event_name="push",
            path=attempt.run.path,
            source_commit=attempt.run.source_commit,
        )
        self.check_graph(run.pk, None, None, None)
        self.assertTrue(ActionAttemptGraph.objects.filter(attempt=attempt).exists())
        rejected = ActionAttempt.objects.create(
            run=attempt.run,
            repo=self.repo_row,
            attempt_number=2,
            admission_id=2,
            actor=self.repo_row.owner,
            original_owner=self.repo_row.owner,
            trigger_kind="automatic",
            engine_revision=attempt.engine_revision,
            inputs={},
            status="rejected",
            reason="approval_fingerprint_mismatch",
            diagnostics=[],
            visibility_version=attempt.visibility_version,
            mode_version=attempt.mode_version,
        )
        self.check_graph(attempt.run_id, rejected.pk, 2, None)

    def test_member_scope_and_request_shape(self):
        attempt, _ = self.start(m5.GRAPH_WORKFLOW)
        path = f"{self.actions_url}/runs/{attempt.run_id}/graph"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.client.force_login(User.objects.create_user("visitor"))
        self.error(self.client.get(path), 404, "repository_not_found")
        self.error(self.member.get(path + "?attempt=1"), 400, "invalid_input")
        self.error(self.member.post(path), 404, "not_found")
        other = self.post(self.owner, "/api/v1/repos", name="other").json()["id"]
        foreign = f"/api/v1/repos/{other}/actions/runs/{attempt.run_id}"
        self.error(self.owner.get(foreign + "/graph"), 404, "not_found")
        self.assertEqual(self.owner.get(foreign + "/graph").json(), self.owner.get(foreign).json())
        for repo_id, expected in ((self.repo_row.pk, 200), (other, 404)):
            token = self.post(sign_in(), TOKENS, **issuance(repo_id=str(repo_id))).json()["token"]
            response = bearer(token).get(path)
            self.assertEqual(response.status_code, expected, response.content)
        self.write(self.url + "/visibility", visibility="public", confirm="lab/relay")
        self.error(self.client.get(path), 403, "forbidden")


class StoredGraphTests(SimpleTestCase):
    def test_legacy_templates_and_ordered_distinct_needs(self):
        stored = ActionAttemptGraph(
            templates={
                "last": {
                    "needs": ["z", "a", "z"],
                    "name": "private-name",
                    "plan": {"run": "private-command"},
                    "if_expr": "private-expression",
                },
                "z": {"needs": []},
                "a": {"needs": []},
            },
            contexts={"github": {"event": "private-payload"}},
        )
        self.assertEqual(
            run_graph.nodes(stored),
            [
                {"key": "a", "kind": "job", "parent": None, "needs": []},
                {"key": "last", "kind": "job", "parent": None, "needs": ["z", "a"]},
                {"key": "z", "kind": "job", "parent": None, "needs": []},
            ],
        )

    def test_invalid_references_cannot_publish_metadata(self):
        for node in (
            {"call": {"secret": "private"}, "needs": []},
            {"needs": [{"input": "private"}]},
            {"needs": ["private"]},
            {"needs": "private"},
            {"needs": ["build"]},
        ):
            with self.subTest(node=node), self.assertRaises(Unavailable) as error:
                run_graph.nodes(ActionAttemptGraph(templates={"build": node}, contexts={}))
            self.assertNotIn("private", error.exception.detail)

    def test_graph_limits_count_calls_and_jobs_together(self):
        jobs = {f"j{i}": {"needs": []} for i in range(255)}
        stored = ActionAttemptGraph(templates=jobs, contexts={"_calls": {"call": {"needs": []}}})
        self.assertEqual(len(run_graph.nodes(stored)), 256)
        jobs["another"] = {"needs": []}
        with self.assertRaises(Unavailable):
            run_graph.nodes(stored)
