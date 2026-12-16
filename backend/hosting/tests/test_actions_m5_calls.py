"""M5c: local reusable workflow calls, flattened into the attempt's job graph."""

import json
from types import SimpleNamespace

from django.db import IntegrityError, connection, transaction
from django.test import override_settings

from hosting.actions import graph as actions_graph
from hosting.errors import Problem
from hosting.models import ActionAttempt, ActionAttemptGraph, ActionCallInstance, ActionRun

from . import test_actions_m5 as m5
from .test_landing import LandingCase
from .test_reviews import key

MAIN = """name: Main
on:
  workflow_dispatch:
jobs:
  prep:
    runs-on: ubuntu-latest
    outputs:
      v: ${{ steps.s.outputs.v }}
    steps:
      - id: s
        run: echo v=1.2 >> "$GITHUB_OUTPUT"
  build:
    needs: prep
    uses: ./.github/workflows/build.yml
    permissions:
      contents: none
    with:
      flag: false
      version: ${{ needs.prep.outputs.v }}
  deploy:
    needs: build
    if: needs.build.outputs.tag == 'v-1.2'
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ needs.build.outputs.tag }}"
"""

BUILD = """name: Build
on:
  workflow_call:
    inputs:
      flag:
        type: boolean
        required: true
      version:
        type: string
        required: true
      level:
        type: number
        default: 3
    outputs:
      tag:
        value: ${{ jobs.inner.outputs.tag }}
jobs:
  check:
    if: inputs.flag == false
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - run: echo "${{ inputs.version }}"
  inner:
    needs: check
    uses: ./.github/workflows/leaf.yml
    with:
      version: ${{ inputs.version }}
"""

LEAF = """name: Leaf
on:
  workflow_call:
    inputs:
      version:
        type: string
        required: true
    outputs:
      tag:
        value: v-${{ jobs.tagger.outputs.t }}
jobs:
  tagger:
    runs-on: ubuntu-latest
    outputs:
      t: ${{ steps.t.outputs.t }}
    steps:
      - id: t
        run: echo t=1.2 >> "$GITHUB_OUTPUT"
"""


def caller(job_yaml, *, extra_jobs=""):
    return f"""name: Caller
on:
  workflow_dispatch:
jobs:
{job_yaml}{extra_jobs}"""


SIMPLE = """name: Simple
on:
  workflow_call:
    inputs:
      flag:
        type: boolean
        default: true
jobs:
  only:
    runs-on: ubuntu-latest
    steps:
      - run: echo only
  second:
    needs: only
    runs-on: ubuntu-latest
    steps:
      - run: echo second
"""


class ActionsM5CallTests(m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()

    def approved(self, files, root):
        commit = self.commit_files(files, f"add {root}")
        return self.approve(f".github/workflows/{root}", commit)["id"], commit

    def dispatched(self, pol, commit):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(pol, ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionRun.objects.get(pk=resp.json()["id"]).attempts.get()

    def refused(self, pol, commit):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(pol, ref=commit)
        self.assertEqual(resp.status_code, 400, resp.content)
        return resp.json()["code"]

    def finish(self, scope, **kwargs):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertIsNotNone(claimed)
            done = self.drive(self.token, claimed, scope, **kwargs)
        return claimed, done

    def instances(self, attempt):
        return {c.call_path: (c.run, c.inputs, c.reason) for c in ActionCallInstance.objects.filter(attempt=attempt)}

    def test_nested_calls_pass_typed_inputs_outputs_and_narrowed_permissions(self):
        pol, commit = self.approved(
            {
                ".github/workflows/main.yml": MAIN,
                ".github/workflows/build.yml": BUILD,
                ".github/workflows/leaf.yml": LEAF,
            },
            "main.yml",
        )
        attempt = self.dispatched(pol, commit)
        stored = ActionAttemptGraph.objects.get(attempt=attempt)
        self.assertEqual(sorted(stored.templates), ["build/check", "build/inner/tagger", "deploy", "prep"])
        self.assertEqual(sorted(stored.contexts[actions_graph.CALLS_KEY]), ["build", "build/inner"])
        self.assertEqual([r.job_id for r in self.rows(attempt)], ["prep"])

        self.finish("sc-prep", job_outputs={"v": "1.2"})
        self.assertEqual(
            self.instances(attempt),
            {"build": (True, {"flag": False, "version": "1.2", "level": 3}, "running")},
        )
        check = self.rows(attempt, "build/check")
        self.assertEqual(len(check), 1)
        self.assertEqual(check[0].call_path, "build")
        self.assertEqual(check[0].plan["job_name"], "build / check")
        self.assertEqual(check[0].plan["inputs"], {"flag": False, "version": "1.2", "level": 3})
        # The repository ceiling alone would give `contents: read`; the calling job's `none` caps it.
        self.assertEqual(check[0].plan["permissions"].get("contents"), "none")

        self.finish("sc-check")
        self.assertEqual(self.instances(attempt)["build/inner"], (True, {"version": "1.2"}, "running"))
        tagger = self.rows(attempt, "build/inner/tagger")
        self.assertEqual(tagger[0].plan["job_name"], "build / inner / tagger")
        self.assertEqual(tagger[0].call_path, "build/inner")
        self.assertEqual(tagger[0].plan["inputs"], {"version": "1.2"})

        self.finish("sc-tagger", job_outputs={"t": "1.2"})
        deploy = self.rows(attempt, "deploy")
        self.assertEqual([d.status for d in deploy], ["waiting"])
        self.assertEqual(deploy[0].plan["needs"], {"build": {"result": "success", "outputs": {"tag": "v-1.2"}}})
        self.finish("sc-deploy")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "succeeded")

        # A rerun copies the calls with the templates and starts again from the roots.
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            rerun = self.member.post(
                f"{self.actions_url}/runs/{attempt.run_id}/rerun",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(rerun.status_code, 200, rerun.content)
        second = ActionAttempt.objects.filter(run_id=attempt.run_id).order_by("-attempt_number").first()
        self.assertEqual(second.graph.contexts[actions_graph.CALLS_KEY], stored.contexts[actions_graph.CALLS_KEY])
        self.assertEqual([r.job_id for r in self.rows(second)], ["prep"])
        self.assertEqual(self.instances(second), {})

    def test_skipped_call_skips_its_jobs_and_its_dependents(self):
        main = caller(
            "  first:\n    if: false\n    uses: ./.github/workflows/simple.yml\n",
            extra_jobs="  after:\n    needs: first\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo after\n",
        )
        pol, commit = self.approved(
            {".github/workflows/main.yml": main, ".github/workflows/simple.yml": SIMPLE}, "main.yml"
        )
        attempt = self.dispatched(pol, commit)
        self.assertEqual(self.instances(attempt), {"first": (False, {}, "condition_false")})
        self.assertEqual(
            [(r.job_id, r.status, r.reason) for r in self.rows(attempt)],
            [
                ("first/only", "skipped", "condition_false"),
                ("first/second", "skipped", "condition_false"),
                ("after", "skipped", "needs_not_successful"),
            ],
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "succeeded")

    def test_invalid_input_fails_every_job_in_the_call(self):
        main = caller(
            "  first:\n    uses: ./.github/workflows/simple.yml\n    with:\n      flag: ${{ 'maybe' }}\n",
            extra_jobs="  after:\n    needs: first\n    if: always()\n    runs-on: ubuntu-latest\n"
            "    steps:\n      - run: echo after\n",
        )
        pol, commit = self.approved(
            {".github/workflows/main.yml": main, ".github/workflows/simple.yml": SIMPLE}, "main.yml"
        )
        attempt = self.dispatched(pol, commit)
        self.assertEqual(self.instances(attempt), {"first": (False, {}, "call_input_type")})
        rows = self.rows(attempt)
        self.assertEqual(
            [(r.job_id, r.status, r.reason) for r in rows],
            [
                ("first/only", "failed", "call_input_type"),
                ("first/second", "failed", "call_input_type"),
                ("after", "waiting", "queued"),
            ],
        )
        self.assertEqual(rows[2].plan["needs"]["first"]["result"], "failure")
        self.finish("sc-after")
        attempt.refresh_from_db()
        self.assertEqual((attempt.status, attempt.reason), ("failed", "call_input_type"))

    def test_matrix_on_a_call_is_refused_at_dispatch(self):
        job = "  first:\n    strategy:\n      matrix:\n        v: [a, b]\n    uses: ./.github/workflows/simple.yml\n"
        pol, commit = self.approved(
            {".github/workflows/matrix.yml": caller(job), ".github/workflows/simple.yml": SIMPLE}, "matrix.yml"
        )
        self.assertEqual(self.refused(pol, commit), "actions_m5_unsupported")

    def test_call_recursion_is_bounded_even_past_validation(self):
        loop = {"id": "again", "uses": "./.github/workflows/loop.yml"}
        validated = {
            "job_plans": [loop],
            "called_workflows": {".github/workflows/loop.yml": {"call": {}, "jobPlans": [loop]}},
        }
        with self.assertRaises(Problem) as caught:
            actions_graph.build_templates(validated, SimpleNamespace(call_ceiling=lambda *args: {}))
        self.assertEqual(caught.exception.code, "actions_call_depth")

    def test_call_growth_is_bounded(self):
        # Validation allows 256 call references; 156 here, but the flattened jobs pass 256.
        files = {}
        for level in range(3):
            jobs = "".join(
                f"  c{i}:\n    uses: ./.github/workflows/grow{level + 1}.yml\n" for i in range(5)
            )
            files[f".github/workflows/grow{level}.yml"] = SIMPLE.replace("jobs:\n", f"jobs:\n{jobs}", 1)
        files[".github/workflows/grow3.yml"] = SIMPLE
        files[".github/workflows/fan.yml"] = caller("  top:\n    uses: ./.github/workflows/grow0.yml\n")
        pol, commit = self.approved(files, "fan.yml")
        self.assertEqual(self.refused(pol, commit), "actions_graph_too_large")

    def test_call_instance_sql_guards(self):
        main = caller(
            "  first:\n    uses: ./.github/workflows/simple.yml\n",
            extra_jobs="  second:\n    needs: first\n    uses: ./.github/workflows/simple.yml\n",
        )
        pol, commit = self.approved(
            {".github/workflows/main.yml": main, ".github/workflows/simple.yml": SIMPLE}, "main.yml"
        )
        attempt = self.dispatched(pol, commit)
        instance = ActionCallInstance.objects.get(attempt=attempt, call_path="first")
        self.assertEqual((instance.run, instance.inputs), (True, {"flag": True}))
        refused = [
            lambda: ActionCallInstance.objects.create(attempt=attempt, call_path="first", run=True, reason="dup"),
            lambda: ActionCallInstance.objects.create(attempt=attempt, call_path="nope", run=True, reason="x"),
            lambda: ActionCallInstance.objects.filter(pk=instance.pk).update(reason="changed"),
            lambda: ActionCallInstance.objects.filter(pk=instance.pk).delete(),
        ]
        for attempt_write in refused:
            with self.subTest(write=attempt_write), self.assertRaises(IntegrityError), transaction.atomic():
                attempt_write()
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO hosting_actioncallinstance (attempt_id, call_path, run, inputs, reason, created_at) "
                "VALUES (%s, 'second', 0, '{\"a\": 1}', 'skipped', CURRENT_TIMESTAMP)",
                [attempt.pk],
            )

    def test_cancelled_run_skips_undecided_calls_and_finishes(self):
        main = caller(
            "  first:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo first\n",
            extra_jobs="  later:\n    needs: first\n    uses: ./.github/workflows/simple.yml\n",
        )
        pol, commit = self.approved(
            {".github/workflows/main.yml": main, ".github/workflows/simple.yml": SIMPLE}, "main.yml"
        )
        attempt = self.dispatched(pol, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.member.post(
                f"{self.actions_url}/runs/{attempt.run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.instances(attempt), {"later": (False, {}, "needs_not_successful")})
        self.assertEqual(
            [(r.job_id, r.status) for r in self.rows(attempt)],
            [("first", "cancelled"), ("later/only", "skipped"), ("later/second", "skipped")],
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "cancelled")
