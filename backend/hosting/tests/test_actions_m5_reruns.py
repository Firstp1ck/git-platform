"""M5c: partial reruns of selected or failed jobs, reusing the rest of the previous attempt."""

import itertools
import json
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings

from hosting.actions import graph as actions_graph
from hosting.errors import Problem
from hosting.models import ActionAttempt, ActionCallInstance, ActionJob, ActionJobOutput, Grant

from . import test_actions_m5 as m5
from .test_actions_m5_calls import SIMPLE, caller
from .test_landing import LandingCase
from .test_reviews import key

GRAPH = """name: Graph
on:
  workflow_dispatch:
jobs:
  a:
    runs-on: ubuntu-latest
    outputs:
      v: ${{ steps.s.outputs.v }}
    steps:
      - id: s
        run: echo v=1 >> "$GITHUB_OUTPUT"
  b:
    needs: a
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ needs.a.outputs.v }}"
  c:
    needs: b
    runs-on: ubuntu-latest
    steps:
      - run: echo c
  d:
    runs-on: ubuntu-latest
    steps:
      - run: echo d
"""


class ActionsM5RerunTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()
        self.scopes = (f"sc-{n}" for n in itertools.count())
        self.alex = get_user_model().objects.get(username="alex")

    def started(self, files, root):
        commit = self.commit_files(files, f"add {root}")
        pol = self.approve(f".github/workflows/{root}", commit)["id"]
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(pol, ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionAttempt.objects.get(run_id=resp.json()["id"])

    def drain(self, *, outputs=None, fail=()):
        """Run every job that becomes claimable; return the job ids in the order they ran."""
        ran = []
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            while True:
                scope = next(self.scopes)
                claimed = self.poll(self.token, scope)
                if claimed is None:
                    return ran
                job_id = ActionJob.objects.get(pk=claimed["job_pk"]).job_id
                ran.append(job_id)
                self.drive(
                    self.token,
                    claimed,
                    scope,
                    exit_code=1 if job_id in fail else 0,
                    job_outputs=(outputs or {}).get(job_id),
                )

    def rerun(self, attempt, client=None, **body):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            return (client or self.owner).post(
                f"{self.actions_url}/runs/{attempt.run_id}/rerun",
                json.dumps({"request_id": key(), **body}),
                content_type="application/json",
            )

    def latest(self, attempt):
        return ActionAttempt.objects.filter(run_id=attempt.run_id).order_by("-attempt_number").first()

    def state(self, attempt):
        return {r.job_id: (r.status, r.reused_from_id) for r in self.rows(attempt)}

    def test_selected_rerun_reruns_dependents_and_reuses_the_rest(self):
        first = self.started({".github/workflows/graph.yml": GRAPH}, "graph.yml")
        self.drain(outputs={"a": {"v": "7"}})
        first.refresh_from_db()
        self.assertEqual(first.status, "succeeded")
        original = {r.job_id: r for r in self.rows(first)}

        nothing = self.rerun(first, failed=True)
        self.assertEqual((nothing.status_code, nothing.json()["code"]), (409, "actions_rerun_nothing_failed"))

        resp = self.rerun(first, jobs=["b"])
        self.assertEqual(resp.status_code, 200, resp.content)
        second = self.latest(first)
        self.assertEqual(second.attempt_number, 2)
        # The owner asked for the rerun; the run still acts as the user who dispatched it.
        self.assertEqual((second.actor.username, second.event_actor_id), (self.owner_user().username, self.alex.pk))
        github = second.graph.contexts["github"]
        self.assertEqual((github["actor"], github["triggering_actor"]), ("alex", second.actor.username))
        self.assertEqual(
            self.state(second),
            {
                "a": ("succeeded", original["a"].pk),
                "d": ("succeeded", original["d"].pk),
                "b": ("waiting", None),
            },
        )
        reused_a = self.rows(second, "a")[0]
        self.assertEqual(ActionJobOutput.objects.get(job=reused_a).outputs, {"v": "7"})
        self.assertEqual(self.rows(second, "b")[0].plan["needs"]["a"]["outputs"], {"v": "7"})

        detail = self.member.get(f"{self.actions_url}/runs/{first.run_id}").json()
        jobs = {j["job_id"]: j for j in detail["latest_attempt"]["jobs"]}
        self.assertEqual(jobs["a"]["reused_from"], original["a"].pk)
        self.assertEqual(len(jobs["a"]["steps"]), 1)
        self.assertEqual(
            (detail["latest_attempt"]["actor"], detail["latest_attempt"]["triggering_actor"]),
            ("alex", second.actor.username),
        )
        logs = self.member.get(f"{self.actions_url}/runs/{first.run_id}/logs?job={reused_a.pk}")
        self.assertEqual(logs.status_code, 200, logs.content)

        self.assertEqual(self.drain(), ["b", "c"])
        second.refresh_from_db()
        self.assertEqual(second.status, "succeeded")

        # A third attempt still points at the rows that ran, not at the copies.
        self.assertEqual(self.rerun(second, jobs=["c"]).status_code, 200)
        third = self.latest(first)
        self.assertEqual(self.state(third)["a"], ("succeeded", original["a"].pk))
        self.assertEqual(self.state(third)["b"][1], self.rows(second, "b")[0].pk)

    def test_failed_rerun_reruns_only_failed_jobs_and_their_dependents(self):
        first = self.started({".github/workflows/graph.yml": GRAPH}, "graph.yml")
        self.drain(fail={"d"})
        first.refresh_from_db()
        self.assertEqual(first.status, "failed")

        resp = self.rerun(first, client=self.member, failed=True)
        self.assertEqual(resp.status_code, 200, resp.content)
        second = self.latest(first)
        self.assertEqual({k: v[0] for k, v in self.state(second).items()}, {
            "a": "succeeded", "b": "succeeded", "c": "succeeded", "d": "waiting",
        })
        self.assertEqual(self.drain(), ["d"])
        second.refresh_from_db()
        self.assertEqual(second.status, "succeeded")

    def test_failed_rerun_includes_failures_tolerated_by_continue_on_error(self):
        first = self.started({".github/workflows/tolerant.yml": m5.TOLERANT_WORKFLOW}, "tolerant.yml")
        self.drain(fail={"probe"})
        first.refresh_from_db()
        self.assertEqual(self.rows(first, "probe")[0].status, "failed")
        resp = self.rerun(first, failed=True)
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.state(self.latest(first))["probe"], ("waiting", None))

    def test_rerun_of_a_job_inside_a_call_keeps_the_call_decision(self):
        main = caller(
            "  first:\n    uses: ./.github/workflows/simple.yml\n",
            extra_jobs="  after:\n    needs: first\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo after\n",
        )
        first = self.started(
            {".github/workflows/main.yml": main, ".github/workflows/simple.yml": SIMPLE}, "main.yml"
        )
        self.drain()
        first.refresh_from_db()
        self.assertEqual(first.status, "succeeded")

        self.assertEqual(self.rerun(first, jobs=["first/second"]).status_code, 200)
        second = self.latest(first)
        self.assertEqual(
            {c.call_path: (c.run, c.inputs) for c in ActionCallInstance.objects.filter(attempt=second)},
            {"first": (True, {"flag": True})},
        )
        self.assertEqual({k: v[0] for k, v in self.state(second).items()}, {
            "first/only": "succeeded", "first/second": "waiting",
        })
        self.assertEqual(self.rows(second, "first/second")[0].plan["inputs"], {"flag": True})
        self.assertEqual(self.drain(), ["first/second", "after"])
        second.refresh_from_db()
        self.assertEqual(second.status, "succeeded")

        # Selecting the call reruns everything it contains, and it decides again.
        self.assertEqual(self.rerun(second, jobs=["first"]).status_code, 200)
        third = self.latest(first)
        self.assertEqual(self.state(third)["first/only"], ("waiting", None))
        self.assertEqual(self.drain(), ["first/only", "first/second", "after"])

    def test_rerun_body_is_validated(self):
        first = self.started({".github/workflows/graph.yml": GRAPH}, "graph.yml")
        self.drain()
        cases = [
            ({"jobs": ["nope"]}, 400, "actions_rerun_unknown_job"),
            ({"jobs": ["a"], "failed": True}, 400, None),
            ({"failed": False}, 400, None),
            ({"jobs": []}, 400, None),
            ({"jobs": ["a", "a"]}, 400, None),
            ({"jobs": ["x" * 129]}, 400, None),
            ({"jobs": "a"}, 400, None),
            ({"extra": 1}, 400, None),
        ]
        for body, status, code in cases:
            with self.subTest(body=body):
                resp = self.rerun(first, **body)
                self.assertEqual(resp.status_code, status, resp.content)
                if code:
                    self.assertEqual(resp.json()["code"], code)
        self.assertEqual(ActionAttempt.objects.filter(run_id=first.run_id).count(), 1)

    def test_original_actor_must_keep_push_access(self):
        first = self.started({".github/workflows/graph.yml": GRAPH}, "graph.yml")
        self.drain()
        resp = self.rerun(first, jobs=["d"])
        self.assertEqual(resp.status_code, 200, resp.content)
        second = self.latest(first)

        Grant.objects.filter(user=self.alex).delete()
        # The waiting rerun is revalidated before anything runs.
        self.assertEqual(self.drain(), [])
        second.refresh_from_db()
        self.assertEqual((second.status, second.reason), ("invalidated", "grant_changed"))

        refused = self.rerun(second, jobs=["d"])
        self.assertEqual((refused.status_code, refused.json()["code"]), (409, "actions_rerun_actor_unauthorized"))
        refused = self.rerun(second)
        self.assertEqual((refused.status_code, refused.json()["code"]), (409, "actions_rerun_actor_unauthorized"))

    def test_reused_rows_are_checked_by_sql(self):
        first = self.started({".github/workflows/graph.yml": GRAPH}, "graph.yml")
        self.drain()
        self.assertEqual(self.rerun(first, jobs=["d"]).status_code, 200)
        second = self.latest(first)
        source = self.rows(first, "b")[0]
        reused = self.rows(second, "b")[0]

        def refused(sql, params):
            with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cur:
                cur.execute(sql, params)

        insert = (
            "INSERT INTO hosting_actionjob (attempt_id, repo_id, pool_id, pool_policy_revision, call_path,"
            " job_id, matrix_key, runner_label, job_digest, plan, status, conclusion, reason, cancel_requested,"
            " created_at, finished_at, published_at, reused_from_id)"
            " VALUES (%s, %s, %s, %s, '.', %s, '', %s, %s, '{}', %s, %s, 'x', 0, %s, %s, %s, %s)"
        )

        def row(**over):
            values = dict(
                attempt=second.pk, job_id="b2", status=source.status, conclusion=source.conclusion,
                reused_from=source.pk, published_at=source.published_at,
            ) | over
            return [
                values["attempt"], self.repo_row.pk, source.pool_id, source.pool_policy_revision,
                values["job_id"], source.runner_label, source.job_digest, values["status"],
                values["conclusion"], source.finished_at, source.finished_at, values["published_at"],
                values["reused_from"],
            ]

        # Wrong identity, status, publication or direction in time all fail.
        refused(insert, row())
        refused(insert, row(job_id="b", attempt=first.pk))
        refused(insert, row(job_id="d", status="failed", conclusion="failure"))
        refused(insert, row(job_id="d", reused_from=self.rows(first, "d")[0].pk, published_at=None))
        refused("UPDATE hosting_actionjob SET reason = 'changed' WHERE id = %s", [reused.pk])
        refused("UPDATE hosting_actionjob SET reused_from_id = NULL WHERE id = %s", [reused.pk])
        refused("UPDATE hosting_actionattempt SET event_actor_id = NULL WHERE id = %s", [second.pk])

    def owner_user(self):
        return self.repo_row.owner


class RerunSelectionTests(SimpleTestCase):
    def graph(self):
        node = lambda *needs: {"needs": list(needs)}  # noqa: E731
        return SimpleNamespace(
            templates={"k/x": node(), "k/y": node("k/x"), "z": node("k"), "w": node()},
            contexts={actions_graph.CALLS_KEY: {"k": node()}},
        )

    def select(self, instances, **kwargs):
        return actions_graph.rerun_selection(self.graph(), [], instances, **kwargs)

    def test_member_rerun_keeps_a_call_that_ran(self):
        ran = {"k": SimpleNamespace(run=True)}
        self.assertEqual(self.select(ran, jobs=["k/y"]), {"k/y", "z"})

    def test_member_rerun_reruns_a_call_that_did_not_run(self):
        self.assertEqual(self.select({}, jobs=["k/y"]), {"k", "k/x", "k/y", "z"})

    def test_call_rerun_includes_every_member(self):
        ran = {"k": SimpleNamespace(run=True)}
        self.assertEqual(self.select(ran, jobs=["k"]), {"k", "k/x", "k/y", "z"})

    def test_unknown_key_is_refused(self):
        with self.assertRaises(Problem) as caught:
            self.select({}, jobs=["k/missing"])
        self.assertEqual(caught.exception.code, "actions_rerun_unknown_job")
