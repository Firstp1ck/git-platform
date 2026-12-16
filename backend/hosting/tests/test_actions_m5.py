"""M5 Actions tests: job graph, matrix expansion, job outputs, fail-fast, max-parallel and guards."""

import json
import math
import os
import shutil
import subprocess
import tempfile
from datetime import timedelta
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from hosting.actions import expressions as port_loader
from hosting.actions import graph as actions_graph
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionAttempt,
    ActionAttemptGraph,
    ActionEvent,
    ActionJob,
    ActionJobOutput,
    ActionRun,
)

from . import test_actions_m2 as m2
from .base import git
from .test_actions_m2 import IMAGE_DIGEST, _valid_enforcement
from .test_landing import LandingCase
from .test_reviews import key

REPO_ROOT = Path(__file__).resolve().parents[3]
VALIDATION_DIR = REPO_ROOT / "tests" / "actions" / "validation"

GRAPH_WORKFLOW = """name: Graph
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    outputs:
      flavours: ${{ steps.pick.outputs.list }}
    steps:
      - id: pick
        run: echo 'list=["a","b"]' >> "$GITHUB_OUTPUT"
  test:
    needs: build
    runs-on: ubuntu-latest
    strategy:
      max-parallel: 1
      matrix:
        flavour: ${{ fromJSON(needs.build.outputs.flavours) }}
        os: [linux]
    steps:
      - run: echo "${{ matrix.flavour }}"
  report:
    needs: test
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "${{ needs.test.result }}"
  deploy:
    needs: test
    runs-on: ubuntu-latest
    steps:
      - run: echo deploy
"""

LISTENER_WORKFLOW = """name: Listener
on:
  workflow_run:
    workflows: [Graph, Tolerant]
    types: [completed]
jobs:
  noop:
    runs-on: ubuntu-latest
    steps:
      - run: echo listened
"""

TOLERANT_WORKFLOW = """name: Tolerant
on:
  workflow_dispatch:
jobs:
  probe:
    runs-on: ubuntu-latest
    continue-on-error: true
    steps:
      - run: exit 1
  after:
    needs: probe
    runs-on: ubuntu-latest
    steps:
      - run: echo after
  on-fail:
    needs: probe
    if: failure()
    runs-on: ubuntu-latest
    steps:
      - run: echo on-fail
"""

CANCEL_WORKFLOW = """name: Cancel
on:
  workflow_dispatch:
jobs:
  first:
    runs-on: ubuntu-latest
    steps:
      - run: sleep 60
  cleanup:
    needs: first
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo cleanup
  later:
    needs: first
    runs-on: ubuntu-latest
    steps:
      - run: echo later
"""

SKIP_WORKFLOW = """name: Skip
on:
  workflow_dispatch:
jobs:
  cell:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        v: [a, b]
    steps:
      - if: matrix.v == 'a' && strategy.job-total == 2
        run: echo a-only
      - if: github.token != ''
        run: echo token
"""

AXIS = "[1, 2, 3, 4, 5, 6, 7]"
BAD_GRAPH_WORKFLOW = f"""name: Bad Graph
on:
  workflow_dispatch:
jobs:
  big:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        a: {AXIS}
        b: {AXIS}
        c: {AXIS}
    steps:
      - run: echo big
  broken:
    runs-on: ubuntu-latest
    if: fromJSON('{{')
    steps:
      - run: echo broken
  fine:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        n: [1, 2]
        include:
          - n: 2
            extra: yes
          - n: 3
        exclude:
          - n: 1
    steps:
      - run: echo fine
"""


class M5Helpers:
    """Repository, pool and supervisor helpers shared by the M5 test classes (not a TestCase)."""

    # Borrowed through the module so the M2 test class is not collected a second time here.
    commit_files = m2.ActionsM2ControlPlaneTests.commit_files
    approve = m2.ActionsM2ControlPlaneTests.approve
    dispatch = m2.ActionsM2ControlPlaneTests.dispatch
    sup_post = m2.ActionsM2ControlPlaneTests.sup_post

    def setUp(self):
        super().setUp()
        self.actions_url = self.url + "/actions"
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.work_dir, "clone", str(self.bare), "work")
        self.work = self.work_dir / "work"
        git(self.work, "config", "user.name", "Owner")
        git(self.work, "config", "user.email", "owner@example.test")

    def enroll(self, max_concurrent_jobs=4):
        pool = actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=IMAGE_DIGEST,
            enabled=True,
            memory_mib=4096,
            scratch_mib=16384,
            max_concurrent_jobs=max_concurrent_jobs,
        )
        _sup, token = actions_workers.enroll_supervisor(pool, "sup-1", machine_id="m-durable")
        return pool, token

    def poll(self, token, scope):
        resp = self.sup_post(
            token,
            "/api/v1/actions/supervisor/poll",
            {
                "machine_id": "m-durable",
                "scope_id": scope,
                "image_digest": IMAGE_DIGEST,
                "protocol_version": 1,
                "enforcement": _valid_enforcement(),
            },
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["job"]

    def drive(self, token, claimed, scope, *, exit_code=0, job_outputs=None, cancelled=False):
        """Run a claimed job through permit, steps, cleanup and completion; return the complete body."""
        cid = claimed["claim_id"]
        seq = iter(range(1, 1000))

        def obs(kind, payload):
            n = next(seq)
            resp = self.sup_post(
                token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": n,
                    "message_id": f"{cid}-{n}",
                    "kind": kind,
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": scope,
                    "payload": payload,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            return resp.json()

        permit = self.sup_post(
            token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
        )
        self.assertEqual(permit.status_code, 200, permit.content)
        obs("launch_ack", {"permit_id": permit.json()["permit_id"]})
        if not cancelled:
            for step in claimed["plan"]["steps"]:
                obs("step_start", {"ordinal": step["ordinal"], "phase": "main"})
                obs(
                    "step_end",
                    {"ordinal": step["ordinal"], "phase": "main", "exit_code": exit_code},
                )
        obs("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        payload = {}
        if job_outputs is not None:
            payload["job_outputs"] = job_outputs
        return obs("complete", payload)

    def rows(self, attempt, job_id=None):
        qs = ActionJob.objects.filter(attempt=attempt).order_by("id")
        if job_id is not None:
            qs = qs.filter(job_id=job_id)
        return list(qs)

    def completed_events(self, attempt):
        return ActionEvent.objects.filter(
            repo=self.repo_row, origin_op=f"workflow_run:{attempt.pk}:completed"
        )

    def observe(self, token, claimed, scope, steps):
        """Send launch_ack and then each (kind, payload) observation for a claimed job."""
        cid = claimed["claim_id"]
        permit = self.sup_post(
            token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
        )
        self.assertEqual(permit.status_code, 200, permit.content)
        out = []
        for n, (kind, payload) in enumerate(
            [("launch_ack", {"permit_id": permit.json()["permit_id"]}), *steps], start=1
        ):
            out.append(
                self.sup_post(
                    token,
                    f"/api/v1/actions/supervisor/claims/{cid}/observe",
                    {
                        "sequence": n,
                        "message_id": f"{cid}-{n}",
                        "kind": kind,
                        "job_digest": claimed["job_digest"],
                        "machine_id": "m-durable",
                        "scope_id": scope,
                        "payload": payload,
                    },
                )
            )
        return out[1:]

    def start(self, workflow, name="wf.yml", **enroll):
        """Commit, approve and dispatch one workflow; return (attempt, supervisor token)."""
        path = f".github/workflows/{name}"
        commit = self.commit_files({path: workflow}, f"add {name}")
        pol = self.approve(path, commit)
        _pool, token = self.enroll(**enroll)
        with override_settings(ACTIONS_ENABLED=True):
            resp = self.dispatch(pol["id"], ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionRun.objects.get(pk=resp.json()["id"]).attempts.get(), token


class ActionsM5GraphTests(M5Helpers, LandingCase):
    def test_graph_outputs_dynamic_matrix_max_parallel_fail_fast_and_always(self):
        c1 = self.commit_files(
            {
                ".github/workflows/graph.yml": GRAPH_WORKFLOW,
                ".github/workflows/listener.yml": LISTENER_WORKFLOW,
            },
            "add graph",
        )
        pol = self.approve(".github/workflows/graph.yml", c1)
        self.approve(".github/workflows/listener.yml", c1)
        _pool, token = self.enroll()

        with override_settings(ACTIONS_ENABLED=True):
            resp = self.dispatch(pol["id"], ref=c1)
            self.assertEqual(resp.status_code, 200, resp.content)
            attempt = ActionRun.objects.get(pk=resp.json()["id"]).attempts.get()
            graph_row = ActionAttemptGraph.objects.get(attempt=attempt)
            self.assertEqual(sorted(graph_row.templates), ["build", "deploy", "report", "test"])
            self.assertEqual([r.job_id for r in self.rows(attempt)], ["build"])
            self.assertEqual(attempt.status, "waiting")

            build = self.poll(token, "sc-build")
            self.assertEqual(build["plan"]["job_outputs"], {"flavours": "${{ steps.pick.outputs.list }}"})
            done = self.drive(
                token,
                build,
                "sc-build",
                job_outputs={"flavours": '["a","b"]', "undeclared": "dropped"},
            )
            self.assertEqual(done["job_status"], "succeeded")
            stored = ActionJobOutput.objects.get(job_id=build["job_pk"])
            self.assertEqual(stored.outputs, {"flavours": '["a","b"]'})
            self.assertEqual(stored.dropped, ["undeclared"])

            cells = self.rows(attempt, "test")
            self.assertEqual(
                [c.matrix_key for c in cells],
                ['000:{"flavour":"a","os":"linux"}', '001:{"flavour":"b","os":"linux"}'],
            )
            first = cells[0].plan
            self.assertEqual(first["job_name"], "test (a, linux)")
            self.assertEqual(first["matrix"], {"flavour": "a", "os": "linux"})
            self.assertEqual(
                first["strategy"],
                {"fail-fast": True, "job-index": 0, "job-total": 2, "max-parallel": 1},
            )
            self.assertEqual(
                first["needs"], {"build": {"result": "success", "outputs": {"flavours": '["a","b"]'}}}
            )
            self.assertNotEqual(cells[0].job_digest, cells[1].job_digest)

            # max-parallel 1 keeps the second cell waiting while the first holds a claim.
            cell = self.poll(token, "sc-cell-0")
            self.assertEqual(cell["job_pk"], cells[0].pk)
            self.assertIsNone(self.poll(token, "sc-cell-1"))
            self.assertEqual(ActionJob.objects.get(pk=cells[1].pk).status, "waiting")

            # A failing cell cancels its unfinished sibling (fail-fast defaults to true).
            failed = self.drive(token, cell, "sc-cell-0", exit_code=1)
            self.assertEqual(failed["job_status"], "failed")
            sibling = ActionJob.objects.get(pk=cells[1].pk)
            self.assertEqual((sibling.status, sibling.reason), ("cancelled", "fail_fast"))

            # report runs under always(); deploy is skipped because its need failed.
            deploy = self.rows(attempt, "deploy")
            self.assertEqual(
                [(d.status, d.reason) for d in deploy], [("skipped", "needs_not_successful")]
            )
            report_rows = self.rows(attempt, "report")
            self.assertEqual([r.status for r in report_rows], ["waiting"])
            self.assertEqual(report_rows[0].plan["needs"]["test"]["result"], "failure")
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, "waiting")
            self.assertFalse(self.completed_events(attempt).exists())

            report = self.poll(token, "sc-report")
            self.drive(token, report, "sc-report")
            attempt.refresh_from_db()
            self.assertEqual((attempt.status, attempt.reason), ("failed", "step_failed"))
            events = list(self.completed_events(attempt))
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].payload["conclusion"], "failure")

            # Refreshing a terminal attempt again emits nothing new.
            actions_graph.refresh_attempt(attempt)
            actions_graph.advance(attempt.pk)
            self.assertEqual(self.completed_events(attempt).count(), 1)

            # A rerun copies the stored templates into a fresh graph and starts from the roots.
            rerun = self.member.post(
                f"{self.actions_url}/runs/{attempt.run_id}/rerun",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(rerun.status_code, 200, rerun.content)
            second = ActionAttempt.objects.filter(run_id=attempt.run_id).order_by("-attempt_number").first()
            self.assertNotEqual(second.pk, attempt.pk)
            self.assertEqual(second.graph.templates, graph_row.templates)
            self.assertEqual([r.job_id for r in self.rows(second)], ["build"])
            self.assertEqual(second.graph.contexts["github"]["run_attempt"], "2")

    def test_continue_on_error_counts_as_success_for_dependents(self):
        c1 = self.commit_files({".github/workflows/tolerant.yml": TOLERANT_WORKFLOW}, "add tolerant")
        pol = self.approve(".github/workflows/tolerant.yml", c1)
        _pool, token = self.enroll()
        with override_settings(ACTIONS_ENABLED=True):
            run_id = self.dispatch(pol["id"], ref=c1).json()["id"]
            attempt = ActionRun.objects.get(pk=run_id).attempts.get()
            probe = self.poll(token, "sc-probe")
            self.assertTrue(probe["plan"]["continue_on_error"])
            self.drive(token, probe, "sc-probe", exit_code=1)
            self.assertEqual(self.rows(attempt, "probe")[0].conclusion, "failure")
            on_fail = self.rows(attempt, "on-fail")
            self.assertEqual([(r.status, r.reason) for r in on_fail], [("skipped", "condition_false")])
            after = self.poll(token, "sc-after")
            self.assertEqual(after["plan"]["needs"]["probe"]["result"], "success")
            self.drive(token, after, "sc-after")
            attempt.refresh_from_db()
            self.assertEqual(attempt.status, "succeeded")

    def test_cancel_runs_always_jobs_and_skips_the_rest(self):
        c1 = self.commit_files({".github/workflows/cancel.yml": CANCEL_WORKFLOW}, "add cancel")
        pol = self.approve(".github/workflows/cancel.yml", c1)
        _pool, token = self.enroll()
        with override_settings(ACTIONS_ENABLED=True):
            run_id = self.dispatch(pol["id"], ref=c1).json()["id"]
            attempt = ActionRun.objects.get(pk=run_id).attempts.get()
            first = self.poll(token, "sc-first")
            permit = self.sup_post(
                token,
                f"/api/v1/actions/supervisor/claims/{first['claim_id']}/permit",
                {"message_id": "cp-1"},
            ).json()
            self.sup_post(
                token,
                f"/api/v1/actions/supervisor/claims/{first['claim_id']}/observe",
                {
                    "sequence": 1,
                    "message_id": "cx-1",
                    "kind": "launch_ack",
                    "job_digest": first["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": "sc-first",
                    "payload": {"permit_id": permit["permit_id"]},
                },
            )
            cancel = self.member.post(
                f"{self.actions_url}/runs/{run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(cancel.status_code, 200, cancel.content)
            self.assertEqual(cancel.json()["status"], "cancelling")
            for n, kind, payload in (
                (2, "cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}),
                (3, "complete", {}),
            ):
                resp = self.sup_post(
                    token,
                    f"/api/v1/actions/supervisor/claims/{first['claim_id']}/observe",
                    {
                        "sequence": n,
                        "message_id": f"cx-{n}",
                        "kind": kind,
                        "job_digest": first["job_digest"],
                        "machine_id": "m-durable",
                        "scope_id": "sc-first",
                        "payload": payload,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.content)
            self.assertEqual(self.rows(attempt, "first")[0].status, "cancelled")
            self.assertEqual(
                [(r.status, r.reason) for r in self.rows(attempt, "later")],
                [("skipped", "needs_not_successful")],
            )
            cleanup = self.poll(token, "sc-cleanup")
            self.assertEqual(cleanup["plan"]["needs"]["first"]["result"], "cancelled")
            self.drive(token, cleanup, "sc-cleanup")
            attempt.refresh_from_db()
            self.assertEqual((attempt.status, attempt.reason), ("cancelled", "cancelled"))

    def test_step_skip_is_checked_against_matrix_contexts(self):
        c1 = self.commit_files({".github/workflows/skip.yml": SKIP_WORKFLOW}, "add skip")
        pol = self.approve(".github/workflows/skip.yml", c1)
        _pool, token = self.enroll()
        with override_settings(ACTIONS_ENABLED=True):
            self.assertEqual(self.dispatch(pol["id"], ref=c1).status_code, 200)

            def skips(scope, ordinals):
                claimed = self.poll(token, scope)
                cid = claimed["claim_id"]
                permit = self.sup_post(
                    token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
                ).json()
                codes = []
                for n, (kind, payload) in enumerate(
                    [("launch_ack", {"permit_id": permit["permit_id"]})]
                    + [("step_skip", {"ordinal": o, "phase": "main"}) for o in ordinals],
                    start=1,
                ):
                    resp = self.sup_post(
                        token,
                        f"/api/v1/actions/supervisor/claims/{cid}/observe",
                        {
                            "sequence": n,
                            "message_id": f"{cid}-{n}",
                            "kind": kind,
                            "job_digest": claimed["job_digest"],
                            "machine_id": "m-durable",
                            "scope_id": scope,
                            "payload": payload,
                        },
                    )
                    codes.append((resp.status_code, resp.json().get("code")))
                return claimed, codes[1:]

            # Cell a must run step 1, so the control plane refuses the claimed skip.
            cell_a, codes_a = skips("sc-a", [1])
            self.assertEqual(cell_a["plan"]["matrix"], {"v": "a"})
            self.assertEqual(codes_a, [(409, "actions_invalid_step_skip")])
            self.assertEqual(ActionJob.objects.get(pk=cell_a["job_pk"]).status, "recovery_required")

            # Verified cleanup lifts the quarantine so the same machine can take the second cell.
            actions_workers.resolve_recovery(
                cell_a["job_pk"],
                cleanup_proof=m2._valid_cleanup_proof("m-durable", "sc-a"),
                outcome="failed",
            )
            # Cell b skips step 1 legitimately; step 2 reads github.token, which the control plane
            # cannot reproduce, so the supervisor's skip is accepted.
            cell_b, codes_b = skips("sc-b", [1, 2])
            self.assertEqual(cell_b["plan"]["matrix"], {"v": "b"})
            self.assertEqual([c for c, _ in codes_b], [200, 200])

    def test_matrix_bounds_expression_errors_include_and_exclude(self):
        c1 = self.commit_files({".github/workflows/bad.yml": BAD_GRAPH_WORKFLOW}, "add bad graph")
        pol = self.approve(".github/workflows/bad.yml", c1)
        self.enroll()
        with override_settings(ACTIONS_ENABLED=True):
            resp = self.dispatch(pol["id"], ref=c1)
            self.assertEqual(resp.status_code, 200, resp.content)
            attempt = ActionRun.objects.get(pk=resp.json()["id"]).attempts.get()
            big = self.rows(attempt, "big")
            self.assertEqual([(r.status, r.reason) for r in big], [("failed", "matrix_too_large")])
            self.assertEqual(big[0].plan["graph_error"]["code"], "matrix_too_large")
            broken = self.rows(attempt, "broken")
            self.assertEqual([(r.status, r.reason) for r in broken], [("failed", "expression_error")])
            fine = self.rows(attempt, "fine")
            self.assertEqual(
                [r.plan["matrix"] for r in fine], [{"n": 2, "extra": "yes"}, {"n": 3}]
            )
            self.assertFalse(fine[0].plan["fail_fast"])
            self.assertEqual(attempt.status, "waiting")

    def test_graph_sql_guards(self):
        c1 = self.commit_files({".github/workflows/cancel.yml": CANCEL_WORKFLOW}, "add cancel")
        pol = self.approve(".github/workflows/cancel.yml", c1)
        self.enroll()
        with override_settings(ACTIONS_ENABLED=True):
            run_id = self.dispatch(pol["id"], ref=c1).json()["id"]
        attempt = ActionRun.objects.get(pk=run_id).attempts.get()
        first = self.rows(attempt, "first")[0]

        def refused(sql, params):
            with self.assertRaises(IntegrityError), transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(sql, params)

        table = ActionAttemptGraph._meta.db_table
        job_table = ActionJob._meta.db_table
        out_table = ActionJobOutput._meta.db_table
        attempt_table = ActionAttempt._meta.db_table
        refused(f"UPDATE {table} SET templates = '{{}}' WHERE attempt_id = %s", [attempt.pk])
        refused(f"UPDATE {table} SET contexts = '{{}}' WHERE attempt_id = %s", [attempt.pk])
        refused(f"DELETE FROM {table} WHERE attempt_id = %s", [attempt.pk])
        refused(
            f"INSERT INTO {table} (attempt_id, templates, contexts, max_jobs, created_at) "
            "VALUES (%s, '{}', '{}', 1, %s)",
            [attempt.pk, timezone.now()],
        )
        # cancel_requested_at may be set once and never changed again.
        with connection.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET cancel_requested_at = %s WHERE attempt_id = %s",
                [timezone.now(), attempt.pk],
            )
        refused(
            f"UPDATE {table} SET cancel_requested_at = %s WHERE attempt_id = %s",
            [timezone.now(), attempt.pk],
        )
        # A job row must belong to a template of its attempt's graph.
        refused(f"UPDATE {job_table} SET job_id = 'ghost' WHERE id = %s", [first.pk])
        # Outputs only for finished jobs, and never rewritten.
        refused(
            f"INSERT INTO {out_table} (job_id, outputs, dropped, created_at) VALUES (%s, '{{}}', '[]', %s)",
            [first.pk, timezone.now()],
        )
        ActionJob.objects.filter(pk=first.pk).update(
            status="cancelled", conclusion="cancelled", finished_at=timezone.now()
        )
        ActionJobOutput.objects.create(job=first, outputs={"a": "1"}, dropped=[])
        refused(f"UPDATE {out_table} SET outputs = '{{}}' WHERE job_id = %s", [first.pk])
        refused(f"DELETE FROM {out_table} WHERE job_id = %s", [first.pk])
        # The attempt cannot finish while templates have no job rows yet.
        refused(
            f"UPDATE {attempt_table} SET status = 'succeeded' WHERE id = %s", [attempt.pk]
        )

        # Reversing 0023 is refused while graph rows exist.
        from django.apps import apps
        from django.db.migrations.exceptions import IrreversibleError

        m5_migration = import_module("hosting.migrations.0023_actions_m5_graph")
        with self.assertRaises(IrreversibleError):
            m5_migration.refuse_downgrade(apps, SimpleNamespace(connection=connection))


PARALLEL_WORKFLOW = """name: Parallel
on:
  workflow_dispatch:
jobs:
  one:
    runs-on: ubuntu-latest
    steps:
      - run: exit 1
  two:
    runs-on: ubuntu-latest
    steps:
      - run: echo two
  rescue:
    needs: one
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo rescue
  three:
    needs: rescue
    runs-on: ubuntu-latest
    steps:
      - run: echo three
"""

STEP_COE_WORKFLOW = """name: Step COE
on:
  workflow_dispatch:
jobs:
  steps:
    runs-on: ubuntu-latest
    steps:
      - continue-on-error: ${{ false }}
        run: exit 1
      - continue-on-error: ${{ true }}
        run: exit 1
      - continue-on-error: false
        run: exit 1
"""

BIG_NEEDS_WORKFLOW = """name: Big Needs
on:
  workflow_dispatch:
jobs:
  p1:
    runs-on: ubuntu-latest
    outputs:
      out: ${{ steps.s.outputs.out }}
    steps:
      - id: s
        run: echo p1
  p2:
    runs-on: ubuntu-latest
    outputs:
      out: ${{ steps.s.outputs.out }}
    steps:
      - id: s
        run: echo p2
  both:
    needs: [p1, p2]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo both
"""

SERIAL_WORKFLOW = """name: Serial
on:
  workflow_dispatch:
jobs:
  cell:
    runs-on: ubuntu-latest
    strategy:
      max-parallel: 1
      matrix:
        v: [a, b]
    steps:
      - run: echo cell
"""

WIDE = "[" + ", ".join(str(i) for i in range(256)) + "]"
CAP_WORKFLOW = f"""name: Cap
on:
  workflow_dispatch:
jobs:
  wide1:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        x: {WIDE}
    steps:
      - run: echo one
  wide2:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        x: {WIDE}
    steps:
      - run: echo two
  zz-tail:
    runs-on: ubuntu-latest
    steps:
      - run: echo tail
"""

FAIL_FAST_WORKFLOW = """name: Fail Fast
on:
  workflow_dispatch:
jobs:
  cell:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        v: [a, b]
    steps:
      - if: matrix.v == 'a'
        run: echo a-only
"""

CLEAN = {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}


class ActionsM5ReviewFixTests(M5Helpers, LandingCase):
    """Regressions for the M5a Sol round-1 review findings."""

    def test_parallel_jobs_claim_and_success_needs_every_ancestor(self):
        attempt, token = self.start(PARALLEL_WORKFLOW)
        with override_settings(ACTIONS_ENABLED=True):
            # Claiming `one` moves the attempt to leased; `two` must still be claimable.
            one = self.poll(token, "sc-one")
            two = self.poll(token, "sc-two")
            self.assertIsNotNone(two)
            self.assertEqual(
                sorted(ActionJob.objects.get(pk=j["job_pk"]).job_id for j in (one, two)), ["one", "two"]
            )
            self.assertEqual(ActionJob.objects.get(pk=two["job_pk"]).status, "leased")
            self.drive(token, two, "sc-two")
            self.drive(token, one, "sc-one", exit_code=1)
            rescue = self.poll(token, "sc-rescue")
            self.drive(token, rescue, "sc-rescue")
            # `rescue` succeeded under always(), but `one` failed further up the chain.
            self.assertEqual(
                [(r.status, r.reason) for r in self.rows(attempt, "three")],
                [("skipped", "needs_not_successful")],
            )

    def test_step_continue_on_error_expression_follows_the_supervisor(self):
        attempt, token = self.start(STEP_COE_WORKFLOW)
        with override_settings(ACTIONS_ENABLED=True):
            claimed = self.poll(token, "sc-coe")
            planned = [s["continue_on_error"] for s in claimed["plan"]["steps"]]
            self.assertEqual(planned, ["${{ false }}", "${{ true }}", False])
            # The supervisor's verdict decides expressions; a literal false ignores a claimed true.
            verdicts = [False, True, True]
            steps = []
            for step, verdict in zip(claimed["plan"]["steps"], verdicts):
                steps.append(("step_start", {"ordinal": step["ordinal"], "phase": "main"}))
                steps.append(
                    (
                        "step_end",
                        {
                            "ordinal": step["ordinal"],
                            "phase": "main",
                            "exit_code": 1,
                            "continue_on_error": verdict,
                        },
                    )
                )
            steps += [("cleanup_proof", CLEAN), ("complete", {})]
            for resp in self.observe(token, claimed, "sc-coe", steps):
                self.assertEqual(resp.status_code, 200, resp.content)
            job = ActionJob.objects.get(pk=claimed["job_pk"])
            self.assertEqual(
                [(s.status, s.conclusion) for s in job.steps.filter(phase="main").order_by("ordinal")],
                [("failed", "failure"), ("completed", "success"), ("failed", "failure")],
            )
            self.assertEqual(job.status, "failed")

    def test_oversized_needs_context_fails_the_dependent(self):
        attempt, token = self.start(BIG_NEEDS_WORKFLOW)
        big = "x" * 900_000
        with override_settings(ACTIONS_ENABLED=True):
            for scope in ("sc-p1", "sc-p2"):
                claimed = self.poll(token, scope)
                done = self.drive(token, claimed, scope, job_outputs={"out": big})
                self.assertEqual(done["job_status"], "succeeded")
        both = self.rows(attempt, "both")
        self.assertEqual([(r.status, r.reason) for r in both], [("failed", "needs_outputs_too_large")])
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "failed")

    def test_plan_batch_splits_by_needs_size(self):
        def row(pk, job_id):
            return SimpleNamespace(
                pk=pk, job_id=job_id, conclusion="success", plan={}, status="succeeded",
                finished_at=None, created_at=timezone.now(),
            )

        producers = {f"p{i}": [row(i, f"p{i}")] for i in range(1, 5)}
        outputs = {i: {"out": "y" * 850_000} for i in range(1, 5)}
        templates = {
            **{f"p{i}": {"needs": []} for i in range(1, 5)},
            "d1": {"needs": ["p1"]},
            "d2": {"needs": ["p2"]},
            "d3": {"needs": ["p3"]},
            "d4": {"needs": ["p4"]},
            "d5": {"needs": ["p1", "p2"]},
        }
        fake = SimpleNamespace(templates=templates, contexts={})
        batch, oversized = actions_graph.plan_batch(
            fake, producers, ["d1", "d2", "d3", "d4", "d5"], outputs
        )
        self.assertEqual(batch, ["d1", "d2", "d3"])
        self.assertEqual(oversized, ["d5"])

    def test_executor_outputs_fit_the_completion_body(self):
        from workers.actions import executor

        templates = {"quoted": '"' * 600_000, "plain": "a" * 400_000, "late": "b" * 600_000}
        outputs = executor.evaluate_job_outputs(templates, {"steps": {}}, [])
        self.assertEqual(sorted(outputs), ["plain"])
        body = json.dumps(
            {
                "sequence": 99,
                "message_id": "x" * 64,
                "kind": "complete",
                "job_digest": "f" * 64,
                "machine_id": "m" * 64,
                "scope_id": "s" * 64,
                "payload": {"observed_steps": 256, "job_outputs": outputs},
            },
            separators=(",", ":"),
        )
        self.assertLess(len(body.encode("utf-8")), 1024 * 1024)

    def test_executor_environment_url_is_dropped_when_unusable(self):
        from workers.actions import executor

        ctx = {"steps": {"publish": {"outputs": {"url": "https://prod.test/a", "token": "s3cret"}}}, "cancelled": False, "failed": False}
        evaluate = executor.evaluate_environment_url
        self.assertEqual(evaluate("${{ steps.publish.outputs.url }}", ctx, set()), "https://prod.test/a")
        self.assertEqual(evaluate("https://x.test/${{ steps.publish.outputs.token }}", ctx, {"s3cret"}), None)
        self.assertEqual(evaluate("${{ steps.missing.outputs.url }}", ctx, set()), None)
        self.assertEqual(evaluate("${{ fromJSON('{') }}", ctx, set()), None)
        self.assertEqual(evaluate("https://x.test/" + "a" * 600, ctx, set()), None)
        self.assertEqual(evaluate(None, ctx, set()), None)

    def test_max_parallel_wait_is_not_a_capacity_wait(self):
        attempt, token = self.start(SERIAL_WORKFLOW)
        base = timezone.now()
        with override_settings(ACTIONS_ENABLED=True):
            # The first cell runs 25 minutes after the run was created...
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=25)):
                first = self.poll(token, "sc-a")
                self.drive(token, first, "sc-a")
            # ...so 31 minutes in, the second cell has waited 6 minutes for capacity, not 31.
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=31)):
                second = self.poll(token, "sc-b")
                self.assertIsNotNone(second)
                summary = actions_workers.reconcile()
        self.assertEqual(summary["timed_out_waiting"], 0)

    def test_request_handlers_run_the_evaluator_outside_their_transaction(self):
        depths = []
        real = actions_graph.run_evaluator

        def spy(request):
            depths.append(len(connection.atomic_blocks))
            return real(request)

        baseline = len(connection.atomic_blocks)
        with mock.patch.object(actions_graph, "run_evaluator", spy):
            # No always() job here, so the cancelled run finishes and can be rerun.
            attempt, token = self.start(SERIAL_WORKFLOW)
            with override_settings(ACTIONS_ENABLED=True):
                cancel = self.member.post(
                    f"{self.actions_url}/runs/{attempt.run_id}/cancel",
                    json.dumps({"request_id": key()}),
                    content_type="application/json",
                )
                self.assertEqual(cancel.status_code, 200, cancel.content)
                rerun = self.member.post(
                    f"{self.actions_url}/runs/{attempt.run_id}/rerun",
                    json.dumps({"request_id": key()}),
                    content_type="application/json",
                )
                self.assertEqual(rerun.status_code, 200, rerun.content)
                # Cancelling this run creates its always() job, which needs the evaluator.
                commit = self.commit_files({".github/workflows/cancel.yml": CANCEL_WORKFLOW}, "add cancel")
                pol = self.approve(".github/workflows/cancel.yml", commit)
                run_id = self.dispatch(pol["id"], ref=commit).json()["id"]
                cancel = self.member.post(
                    f"{self.actions_url}/runs/{run_id}/cancel",
                    json.dumps({"request_id": key()}),
                    content_type="application/json",
                )
                self.assertEqual(cancel.status_code, 200, cancel.content)
                cancelled = ActionRun.objects.get(pk=run_id).attempts.get()
                self.assertEqual([r.status for r in self.rows(cancelled, "cleanup")], ["waiting"])
        # Dispatch, rerun, the second dispatch and its cancel each evaluated once.
        self.assertEqual(len(depths), 4)
        self.assertEqual(set(depths), {baseline})

    def test_row_cap_reserves_a_row_for_every_template(self):
        # Templates are evaluated in name order, so zz-tail comes after both wide matrices.
        attempt, _token = self.start(CAP_WORKFLOW)
        rows = self.rows(attempt)
        self.assertLessEqual(len(rows), actions_graph.MAX_GRAPH_JOBS)
        self.assertEqual(len(self.rows(attempt, "wide1")), 256)
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(attempt, "wide2")], [("failed", "graph_too_large")]
        )
        self.assertEqual([r.status for r in self.rows(attempt, "zz-tail")], ["waiting"])

    def test_cancel_during_evaluation_is_not_lost(self):
        attempt, token = self.start(CANCEL_WORKFLOW)
        real = actions_graph.run_evaluator
        calls = []

        def cancel_midway(request):
            report = real(request)
            if not calls:
                calls.append(1)
                with transaction.atomic():
                    actions_graph.request_run_cancel(ActionAttempt.objects.get(pk=attempt.pk), timezone.now())
            return report

        with override_settings(ACTIONS_ENABLED=True):
            first = self.poll(token, "sc-first")
            with mock.patch.object(actions_graph, "run_evaluator", cancel_midway):
                self.drive(token, first, "sc-first")
        self.assertEqual(calls, [1])
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(attempt, "later")],
            [("skipped", "needs_not_successful")],
        )
        self.assertEqual([r.status for r in self.rows(attempt, "cleanup")], ["waiting"])

    def test_recovery_failure_triggers_fail_fast(self):
        attempt, token = self.start(FAIL_FAST_WORKFLOW)
        with override_settings(ACTIONS_ENABLED=True):
            cell_a = self.poll(token, "sc-a")
            self.assertEqual(cell_a["plan"]["matrix"], {"v": "a"})
            # Cell a must run its step, so a claimed skip sends it to recovery.
            (resp,) = self.observe(token, cell_a, "sc-a", [("step_skip", {"ordinal": 1, "phase": "main"})])
            self.assertEqual(resp.status_code, 409, resp.content)
            actions_workers.resolve_recovery(
                cell_a["job_pk"], cleanup_proof=m2._valid_cleanup_proof("m-durable", "sc-a"), outcome="failed"
            )
        sibling = self.rows(attempt, "cell")[1]
        self.assertEqual((sibling.status, sibling.reason), ("cancelled", "fail_fast"))


    # Round-2 regressions.

    def test_fit_request_drops_jobs_until_the_evaluator_input_fits(self):
        def tpl(size):
            return {
                "needs": [],
                "if_expr": None,
                "strategy": {"matrix": {"v": ["x" * size]}},
                "continue_on_error": False,
            }

        templates = {"d1": tpl(10_000), "d2": tpl(10_000), "d3": tpl(30_000)}
        fake = SimpleNamespace(templates=templates, contexts={"github": {}}, cancel_requested_at=None)
        with mock.patch.object(actions_graph, "EVALUATOR_MAX_INPUT", 25_000):
            request, batch, too_large = actions_graph.fit_request(fake, {}, ["d1", "d2", "d3"], {})
            self.assertEqual((batch, too_large), (["d1", "d2"], []))
            self.assertLessEqual(actions_graph.encoded_size(request), 25_000)
            request, batch, too_large = actions_graph.fit_request(fake, {}, ["d3"], {})
            self.assertEqual((request, batch, too_large), (None, [], ["d3"]))

    def test_job_too_large_for_the_evaluator_fails_instead_of_stranding(self):
        attempt, token = self.start(BIG_NEEDS_WORKFLOW)
        with override_settings(ACTIONS_ENABLED=True):
            for scope in ("sc-p1", "sc-p2"):
                claimed = self.poll(token, scope)
                with mock.patch.object(actions_graph, "EVALUATOR_MAX_INPUT", 150_000):
                    self.drive(token, claimed, scope, job_outputs={"out": "z" * 100_000})
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(attempt, "both")],
            [("failed", "evaluation_input_too_large")],
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "failed")

    def test_capacity_clock_restarts_only_when_max_parallel_was_full(self):
        # max-parallel 2 never blocks the second cell: only the one-slot pool does.
        workflow = SERIAL_WORKFLOW.replace("max-parallel: 1", "max-parallel: 2")
        attempt, token = self.start(workflow, max_concurrent_jobs=1)
        base = timezone.now()
        with override_settings(ACTIONS_ENABLED=True):
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=25)):
                first = self.poll(token, "sc-a")
                self.drive(token, first, "sc-a")
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=31)):
                summary = actions_workers.reconcile()
        self.assertEqual(summary["timed_out_waiting"], 1)
        second = self.rows(attempt, "cell")[1]
        self.assertEqual((second.status, second.reason), ("failed", "capacity_timeout"))

    def test_poll_timeout_fail_fast_skips_cancelled_candidates(self):
        attempt, token = self.start(FAIL_FAST_WORKFLOW)
        base = timezone.now()
        with override_settings(ACTIONS_ENABLED=True):
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=31)):
                self.assertIsNone(self.poll(token, "sc-late"))
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(attempt, "cell")],
            [("failed", "capacity_timeout"), ("cancelled", "fail_fast")],
        )


LIVE_GRAPH_WORKFLOW = """name: M5 Live Graph
on:
  workflow_dispatch:
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      colors: ${{ steps.pick.outputs.colors }}
      secret: ${{ steps.pick.outputs.secret }}
    steps:
      - id: pick
        run: |
          echo "::add-mask::hidden-value-77"
          echo 'colors=["red","green"]' >> "$GITHUB_OUTPUT"
          echo "secret=hidden-value-77" >> "$GITHUB_OUTPUT"
  paint:
    needs: plan
    runs-on: ubuntu-latest
    strategy:
      matrix:
        color: ${{ fromJSON(needs.plan.outputs.colors) }}
    steps:
      - if: matrix.color == 'red'
        run: echo "RED_ONLY index=${{ strategy.job-index }}"
      - run: echo "PAINT=${{ matrix.color }} total=${{ strategy.job-total }} secret=[${{ needs.plan.outputs.secret }}]"
  summary:
    needs: [plan, paint]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "SUMMARY=${{ needs.paint.result }} job=${{ github.job }} attempt=${{ github.run_attempt }}"
"""


class ActionsM5LiveGraphTests(m2.ActionsM2EndToEndLinuxSupervisorTests):
    """A real supervisor runs a dependent, dynamic-matrix graph against a live server."""

    # The inherited M2 scenario already runs in its own module.
    test_real_linux_supervisor_end_to_end_and_fresh_rerun_workspace = None

    def test_live_graph_with_outputs_matrix_and_always(self):
        from workers.actions.supervisor import run_once

        work_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(work_parent, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "work")
        work = work_parent / "work"
        git(work, "config", "user.name", "Owner")
        git(work, "config", "user.email", "owner@example.test")
        (work / ".github/workflows/m5.yml").write_text(LIVE_GRAPH_WORKFLOW)
        git(work, "add", "-A")
        git(work, "commit", "-m", "add m5 graph workflow")
        git(work, "push", "origin", "HEAD:refs/heads/main")

        code, pol = self._post(
            self.actions_url + "/approve",
            {"path": ".github/workflows/m5.yml", "ref": "main", "version": "0", "request_id": key()},
        )
        self.assertEqual(code, 200, pol)
        code, run = self._post(
            f"{self.actions_url}/{pol['id']}/dispatch",
            {"ref": "main", "inputs": {}, "request_id": key()},
        )
        self.assertEqual(code, 200, run)

        statuses = []
        for _ in range(4):
            outcome = run_once(
                base_url=self.origin,
                token=self.sup_token,
                image_digest=self.measured_digest,
                scratch_root=self.scratch,
                machine_id="host-e2e",
            )
            self.assertTrue(outcome["claimed"], outcome)
            statuses.append(outcome["result"]["job_status"])
        self.assertEqual(statuses, ["succeeded"] * 4)
        self.assertFalse(
            run_once(
                base_url=self.origin,
                token=self.sup_token,
                image_digest=self.measured_digest,
                scratch_root=self.scratch,
                machine_id="host-e2e",
            )["claimed"]
        )

        code, detail = self._get(f"{self.actions_url}/runs/{run['id']}")
        self.assertEqual(code, 200, detail)
        self.assertEqual(detail["status"], "succeeded")
        jobs = detail["latest_attempt"]["jobs"]
        self.assertEqual(
            [j["name"] for j in jobs], ["plan", "paint (red)", "paint (green)", "summary"]
        )
        parts = []
        for job in jobs:
            code, logs = self._get(f"{self.actions_url}/runs/{run['id']}/logs?job={job['id']}")
            self.assertEqual(code, 200, logs)
            self.assertEqual(logs["job_id"], job["id"])
            parts.extend(c["content"] for c in logs["chunks"])
        combined = "\n".join(parts)
        code, _ = self._get(f"{self.actions_url}/runs/{run['id']}/logs?job=999999")
        self.assertEqual(code, 404)
        self.assertIn("RED_ONLY index=0", combined)
        self.assertEqual(combined.count("RED_ONLY"), 1)
        # A job output that would reveal a masked value is dropped, not masked.
        self.assertIn("PAINT=red total=2 secret=[]", combined)
        self.assertIn("PAINT=green total=2 secret=[]", combined)
        self.assertIn("SUMMARY=success job=summary attempt=1", combined)
        self.assertNotIn("hidden-value-77", combined)


class ActionsM5ExpressionParityTests(SimpleTestCase):
    """The Python port and the pinned upstream evaluator must agree on the shared corpus."""

    @staticmethod
    def _node_results(cases):
        node = shutil.which("node")
        if node is None:
            raise AssertionError("node is required for the expression parity test")
        done = subprocess.run(
            [node, str(VALIDATION_DIR / "evaluate.mjs")],
            input=json.dumps({"mode": "expr", "cases": cases}).encode("utf-8"),
            capture_output=True,
            timeout=60,
            check=True,
        )
        return json.loads(done.stdout)["results"]

    @staticmethod
    def _python_result(port, case):
        status = case["status"]
        functions = {name: (lambda v=value: v) for name, value in status.items()}
        try:
            value = port.evaluate(case["expr"], case["contexts"], functions)
        except port.ExpressionError:
            return {"ok": False}
        return {"ok": True, "value": value, "string": port.to_string(value), "truthy": port.truthy(value)}

    @staticmethod
    def _json_value(value):
        if isinstance(value, float):
            if math.isnan(value) or math.isinf(value):
                return None
            if value == int(value):
                return int(value)
        if isinstance(value, dict):
            return {k: ActionsM5ExpressionParityTests._json_value(v) for k, v in value.items()}
        if isinstance(value, list):
            return [ActionsM5ExpressionParityTests._json_value(v) for v in value]
        return value

    def test_python_port_matches_upstream_on_shared_corpus(self):
        corpus = json.loads((VALIDATION_DIR / "expression-corpus.json").read_text(encoding="utf-8"))
        cases = [
            {"expr": c["expr"], "contexts": corpus["contexts"], "status": corpus["status"]}
            for c in corpus["cases"]
        ]
        node_results = self._node_results(cases)
        port = port_loader.module()
        self.assertGreater(len(cases), 150)
        mismatches = []
        for spec, case, upstream in zip(corpus["cases"], cases, node_results, strict=True):
            mine = self._python_result(port, case)
            if "known_divergence" in spec:
                self.assertTrue(mine["ok"], spec["expr"])
                self.assertEqual(mine["value"], spec["python"], spec["expr"])
                continue
            if mine["ok"] != upstream["ok"]:
                mismatches.append((spec["expr"], "ok", mine, upstream))
                continue
            if not mine["ok"]:
                continue
            if mine["string"] != upstream["string"] or mine["truthy"] != upstream["truthy"]:
                mismatches.append((spec["expr"], "string/truthy", mine, upstream))
            elif self._json_value(mine["value"]) != self._json_value(upstream["value"]):
                mismatches.append((spec["expr"], "value", mine, upstream))
        self.assertEqual(mismatches, [])

    def test_staged_image_files_load(self):
        """The files the Dockerfile copies for M5 load from a staged tree without the repository."""
        with tempfile.TemporaryDirectory() as raw:
            stage = Path(raw)
            val_dir = stage / "tests" / "actions" / "validation"
            val_dir.mkdir(parents=True)
            for name in ("package.json", "package-lock.json", "evaluate.mjs"):
                shutil.copy2(VALIDATION_DIR / name, val_dir / name)
            os.symlink(VALIDATION_DIR / "node_modules", val_dir / "node_modules")
            with self.settings(ACTIONS_EVALUATOR_SCRIPT=val_dir / "evaluate.mjs"):
                report = actions_graph.run_evaluator(
                    {
                        "mode": "gate",
                        "jobs": [{"id": "a", "needs": [], "if_expr": None, "strategy": None}],
                        "contexts": {},
                        "needs_map": {"a": []},
                        "results": {},
                        "cancelled": False,
                        "limits": {"max_matrix": 4},
                    }
                )
            self.assertTrue(report["jobs"]["a"]["run"])
            port_dir = stage / "workers" / "actions"
            port_dir.mkdir(parents=True)
            shutil.copy2(port_loader.PORT_PATH, port_dir / "expressions.py")
            done = subprocess.run(
                [
                    "python3",
                    "-I",
                    "-c",
                    "import runpy,sys; m = runpy.run_path(sys.argv[1]); "
                    "print(m['evaluate_condition']('success()', {}, {'success': lambda: True}))",
                    str(port_dir / "expressions.py"),
                ],
                capture_output=True,
                timeout=30,
                check=True,
            )
            self.assertEqual(done.stdout.strip(), b"True")

