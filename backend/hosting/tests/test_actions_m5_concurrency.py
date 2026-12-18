"""M5b Actions tests: workflow and job concurrency groups."""

from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest import mock

from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from hosting.actions import concurrency
from hosting.actions import workers as actions_workers
from hosting.models import ActionConcurrency, ActionJob, ActionRun, JobAttempt

from . import test_actions_m5 as m5
from .test_landing import LandingCase

CLEAN = {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0}


def workflow(name, concurrency_yaml, *, job_concurrency="", matrix=""):
    return f"""name: {name}
on:
  workflow_dispatch:
{concurrency_yaml}jobs:
  work:
    runs-on: ubuntu-latest
{matrix}{job_concurrency}    steps:
      - run: echo work
"""


SINGLE = workflow("Deploy", "concurrency: deploy-${{ github.ref_name }}prod\n")
SINGLE_UPPER = workflow("Deploy Upper", "concurrency: DEPLOY-${{ github.ref_name }}PROD\n")
CANCELLING = workflow(
    "Deploy Now",
    "concurrency:\n  group: deploy-prod\n  cancel-in-progress: true\n",
)
QUEUED = workflow("Queued", "concurrency:\n  group: queue-${{ github.workflow }}\n  queue: max\n")
INVALID = workflow(
    "Invalid",
    "concurrency:\n  group: bad\n  cancel-in-progress: ${{ true }}\n  queue: max\n",
)
CELLS = workflow(
    "Cells",
    "",
    matrix="    strategy:\n      matrix:\n        v: [a, b]\n",
    job_concurrency="    concurrency: cells-shared\n",
)
CELLS_OWN = workflow(
    "Cells Own",
    "",
    matrix="    strategy:\n      matrix:\n        v: [a, b]\n",
    job_concurrency="    concurrency: own-${{ matrix.v }}\n",
)
DEADLOCK = workflow(
    "Deadlock",
    "concurrency: Lock-Group\n",
    job_concurrency="    concurrency: lock-group\n",
)


class ConcurrencyHelpers(m5.M5Helpers):
    """Pool, dispatch and slot helpers for the concurrency test classes (not a TestCase)."""

    def setUp(self):
        super().setUp()
        self.pool, self.token = self.enroll()

    def approved(self, text, name):
        path = f".github/workflows/{name}"
        commit = self.commit_files({path: text}, f"add {name}")
        return self.approve(path, commit)["id"], commit

    def run_once(self, pol, commit):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(pol, ref=commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionRun.objects.get(pk=resp.json()["id"]).attempts.get()

    def slot(self, attempt, job=None):
        qs = ActionConcurrency.objects.filter(attempt=attempt)
        return qs.get(job=job) if job is not None else qs.get(job__isnull=True)

    def state(self, attempt):
        attempt.refresh_from_db()
        return attempt.status, attempt.reason

    def claim_and_finish(self, attempt, scope):
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertEqual(ActionJob.objects.get(pk=claimed["job_pk"]).attempt_id, attempt.pk)
            self.drive(self.token, claimed, scope)
        return claimed


class ActionsM5ConcurrencyTests(ConcurrencyHelpers, LandingCase):
    def test_single_queue_replaces_pending_case_insensitively_and_promotes(self):
        pol, commit = self.approved(SINGLE, "deploy.yml")
        upper, upper_commit = self.approved(SINGLE_UPPER, "deploy-upper.yml")
        first = self.run_once(pol, commit)
        self.assertEqual(self.slot(first).status, "holding")
        self.assertEqual(len(self.rows(first)), 1)

        second = self.run_once(pol, commit)
        self.assertEqual(self.slot(second).status, "pending")
        self.assertEqual(self.rows(second), [])
        self.assertEqual(self.state(second), ("waiting", "concurrency_pending"))

        # Groups compare case-insensitively, so the upper-case workflow joins the same group and
        # replaces the pending run.
        third = self.run_once(upper, upper_commit)
        self.assertEqual(self.slot(third).group_key, self.slot(first).group_key)
        self.assertEqual(
            (self.slot(second).status, self.slot(second).reason), ("cancelled", "concurrency_replaced")
        )
        self.assertEqual(self.state(second), ("cancelled", "concurrency_replaced"))
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(second)], [("cancelled", "concurrency_replaced")]
        )
        self.assertEqual(self.slot(third).status, "pending")

        # Nothing of the pending run can be claimed while the first run holds the group.
        self.claim_and_finish(first, "sc-first")
        self.assertEqual(self.slot(first).status, "released")
        self.assertEqual(self.slot(third).status, "holding")
        self.assertEqual([r.status for r in self.rows(third)], ["waiting"])
        self.assertEqual(concurrency.run_started_at(third), self.slot(third).acquired_at)
        self.claim_and_finish(third, "sc-third")
        self.assertEqual(self.state(third)[0], "succeeded")

    def test_cancel_in_progress_releases_only_after_cleanup(self):
        pol, commit = self.approved(SINGLE.replace("${{ github.ref_name }}", ""), "deploy.yml")
        now_pol, now_commit = self.approved(CANCELLING, "deploy-now.yml")
        first = self.run_once(pol, commit)
        with override_settings(ACTIONS_ENABLED=True):
            claimed = self.poll(self.token, "sc-first")
            permit = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/permit",
                {"message_id": "cp-1"},
            ).json()

        second = self.run_once(now_pol, now_commit)
        job = ActionJob.objects.get(pk=claimed["job_pk"])
        self.assertEqual((job.status, job.reason), ("cancelling", "concurrency_cancelled"))
        self.assertEqual(self.slot(first).status, "holding")
        self.assertEqual(self.slot(second).status, "pending")

        # The holder keeps the group until its cleanup is proven and the job is terminal.
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            for n, (kind, payload) in enumerate(
                [("launch_ack", {"permit_id": permit["permit_id"]}), ("cleanup_proof", CLEAN)], start=1
            ):
                self.sup_post(
                    self.token,
                    f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/observe",
                    {
                        "sequence": n,
                        "message_id": f"cx-{n}",
                        "kind": kind,
                        "job_digest": claimed["job_digest"],
                        "machine_id": "m-durable",
                        "scope_id": "sc-first",
                        "payload": payload,
                    },
                )
            self.assertEqual(ActionJob.objects.get(pk=job.pk).status, "cleaning")
            self.assertEqual(self.slot(second).status, "pending")
            self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/observe",
                {
                    "sequence": 3,
                    "message_id": "cx-3",
                    "kind": "complete",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": "sc-first",
                    "payload": {},
                },
            )
        self.assertEqual(self.state(first), ("cancelled", "concurrency_cancelled"))
        self.assertEqual(self.slot(first).status, "released")
        self.assertEqual(self.slot(second).status, "holding")
        self.assertEqual([r.status for r in self.rows(second)], ["waiting"])

    def test_queue_max_is_fifo_and_bounded(self):
        pol, commit = self.approved(QUEUED, "queued.yml")
        first = self.run_once(pol, commit)
        second = self.run_once(pol, commit)
        third = self.run_once(pol, commit)
        self.assertEqual(
            [self.slot(a).status for a in (first, second, third)], ["holding", "pending", "pending"]
        )
        with mock.patch.object(concurrency, "MAX_PENDING_PER_GROUP", 2):
            refused = self.run_once(pol, commit)
        self.assertEqual(
            (self.slot(refused).status, self.slot(refused).reason), ("cancelled", "concurrency_queue_full")
        )
        self.assertEqual(self.state(refused), ("cancelled", "concurrency_queue_full"))

        self.claim_and_finish(first, "sc-1")
        self.assertEqual([self.slot(a).status for a in (second, third)], ["holding", "pending"])
        self.claim_and_finish(second, "sc-2")
        self.assertEqual(self.slot(third).status, "holding")

    def test_incompatible_evaluated_options_fail_the_run(self):
        pol, commit = self.approved(INVALID, "invalid.yml")
        attempt = self.run_once(pol, commit)
        self.assertEqual(self.state(attempt), ("failed", "concurrency_invalid"))
        row = self.rows(attempt)[0]
        self.assertEqual(row.plan["graph_error"]["code"], "concurrency_invalid")
        self.assertIn("queue: max", row.plan["graph_error"]["reason"])
        self.assertFalse(ActionConcurrency.objects.filter(attempt=attempt).exists())

    def test_job_groups_serialize_cells_and_hide_pending_jobs_from_poll(self):
        pol, commit = self.approved(CELLS, "cells.yml")
        attempt = self.run_once(pol, commit)
        cell_a, cell_b = self.rows(attempt)
        self.assertEqual(
            [self.slot(attempt, c).status for c in (cell_a, cell_b)], ["holding", "pending"]
        )
        self.assertEqual(self.state(attempt), ("waiting", "concurrency_pending"))
        self.assertEqual(cell_a.plan["concurrency"]["group"], "cells-shared")

        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, "sc-a")
            self.assertEqual(claimed["job_pk"], cell_a.pk)
            self.assertIsNone(self.poll(self.token, "sc-b"))
            self.drive(self.token, claimed, "sc-a")
            self.assertEqual(self.slot(attempt, cell_b).status, "holding")
            second = self.poll(self.token, "sc-b")
        self.assertEqual(second["job_pk"], cell_b.pk)

        own_pol, own_commit = self.approved(CELLS_OWN, "cells-own.yml")
        own = self.run_once(own_pol, own_commit)
        self.assertEqual(
            [self.slot(own, c).status for c in self.rows(own)], ["holding", "holding"]
        )

    def test_job_group_held_by_its_own_run_is_a_deadlock(self):
        pol, commit = self.approved(DEADLOCK, "deadlock.yml")
        attempt = self.run_once(pol, commit)
        self.assertEqual(
            [(r.status, r.reason) for r in self.rows(attempt)], [("cancelled", "concurrency_deadlock")]
        )
        self.assertEqual(self.state(attempt)[0], "cancelled")
        self.assertEqual(self.slot(attempt).status, "released")

    def test_user_cancel_of_a_pending_run_and_wait_timeout(self):
        pol, commit = self.approved(QUEUED, "queued.yml")
        first = self.run_once(pol, commit)
        second = self.run_once(pol, commit)
        third = self.run_once(pol, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.member.post(
                f"{self.actions_url}/runs/{second.run_id}/cancel",
                m5.json.dumps({"request_id": m5.key()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.state(second), ("cancelled", "cancelled"))
        self.assertEqual(self.slot(second).status, "cancelled")

        # Six hours later the reconciler gives up on the remaining pending run.
        later = timezone.now() + timedelta(seconds=concurrency.CONCURRENCY_MAX_WAIT_SECONDS + 60)
        with self.captureOnCommitCallbacks(execute=True):
            changed = concurrency.sweep(now=later)
        self.assertEqual(changed, 1)
        self.assertEqual(
            (self.slot(third).status, self.slot(third).reason), ("cancelled", "concurrency_wait_timeout")
        )
        self.assertEqual(self.state(third), ("cancelled", "concurrency_wait_timeout"))
        self.assertEqual(self.slot(first).status, "holding")

    def test_waiting_for_a_job_group_is_not_a_capacity_wait(self):
        pol, commit = self.approved(CELLS, "cells.yml")
        attempt = self.run_once(pol, commit)
        cell_a, cell_b = self.rows(attempt)
        self.assertEqual(self.slot(attempt, cell_b).status, "pending")
        base = timezone.now()
        with override_settings(ACTIONS_ENABLED=True):
            # Twenty-five minutes in, only the holder can be claimed; the pending cell waits...
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=25)):
                with self.captureOnCommitCallbacks(execute=True):
                    claimed = self.poll(self.token, "sc-a")
                    self.assertEqual(claimed["job_pk"], cell_a.pk)
                    self.assertIsNone(self.poll(self.token, "sc-early"))
                    self.drive(self.token, claimed, "sc-a")
            self.assertEqual(self.slot(attempt, cell_b).status, "holding")
            # ...and its capacity clock starts when it acquired the group, not when it was created.
            with mock.patch("django.utils.timezone.now", return_value=base + timedelta(minutes=31)):
                summary = actions_workers.reconcile()
                self.assertEqual(summary["timed_out_waiting"], 0)
                second = self.poll(self.token, "sc-b")
        self.assertEqual(second["job_pk"], cell_b.pk)

    def test_reconciler_releases_and_promotes_orphaned_groups(self):
        pol, commit = self.approved(QUEUED, "queued.yml")
        first = self.run_once(pol, commit)
        second = self.run_once(pol, commit)
        # Simulate a lost release: the holder finishes without its slot being released.
        job = self.rows(first)[0]
        with mock.patch.object(concurrency, "release_finished"):
            with transaction.atomic():
                from hosting.actions import graph as actions_graph

                actions_graph.cancel_job(job, timezone.now(), "cancelled")
                actions_graph.refresh_attempt(first)
        self.assertEqual(self.state(first)[0], "cancelled")
        self.assertEqual(self.slot(first).status, "holding")
        with self.captureOnCommitCallbacks(execute=True):
            summary = actions_workers.reconcile()
        self.assertGreaterEqual(summary["concurrency_slots"], 1)
        self.assertEqual(self.slot(first).status, "released")
        self.assertEqual(self.slot(second).status, "holding")
        self.assertEqual([r.status for r in self.rows(second)], ["waiting"])

    def test_concurrency_sql_guards(self):
        pol, commit = self.approved(QUEUED, "queued.yml")
        first = self.run_once(pol, commit)
        second = self.run_once(pol, commit)
        holder, pending = self.slot(first), self.slot(second)
        table = ActionConcurrency._meta.db_table

        def refused(sql, params):
            with self.assertRaises(IntegrityError), transaction.atomic():
                with connection.cursor() as cur:
                    cur.execute(sql, params)

        now = timezone.now()
        # A second holder for the same group, and a second workflow slot for one attempt.
        refused(
            f"INSERT INTO {table} (repo_id, group_key, \"group\", attempt_id, job_id, queue, "
            "cancel_in_progress, status, reason, created_at, acquired_at, finished_at) "
            "VALUES (%s, %s, 'x', %s, NULL, 'single', 0, 'holding', 'acquired', %s, %s, NULL)",
            [self.repo_row.pk, holder.group_key, second.pk, now, now],
        )
        # Slots start pending or holding; released slots never come back.
        refused(
            f"INSERT INTO {table} (repo_id, group_key, \"group\", attempt_id, job_id, queue, "
            "cancel_in_progress, status, reason, created_at, acquired_at, finished_at) "
            "VALUES (%s, %s, 'y', %s, %s, 'single', 0, 'released', 'released', %s, %s, %s)",
            [self.repo_row.pk, "0" * 64, first.pk, self.rows(first)[0].pk, now, now, now],
        )
        refused(f"UPDATE {table} SET status = 'released', finished_at = %s WHERE id = %s", [now, pending.pk])
        refused(f"UPDATE {table} SET \"group\" = 'other' WHERE id = %s", [holder.pk])
        refused(f"UPDATE {table} SET group_key = %s WHERE id = %s", ["1" * 64, pending.pk])
        refused(f"DELETE FROM {table} WHERE id = %s", [holder.pk])
        with connection.cursor() as cur:
            cur.execute(
                f"UPDATE {table} SET status = 'released', reason = 'released', finished_at = %s WHERE id = %s",
                [now, holder.pk],
            )
        refused(f"UPDATE {table} SET status = 'holding', finished_at = NULL WHERE id = %s", [holder.pk])

        from django.apps import apps
        from django.db.migrations.exceptions import IrreversibleError

        migration = import_module("hosting.migrations.0024_actions_m5_concurrency")
        with self.assertRaises(IrreversibleError):
            migration.refuse_downgrade(apps, SimpleNamespace(connection=connection))


class ActionsM5ConcurrencyReviewTests(ConcurrencyHelpers, LandingCase):
    """Regressions for the M5b Sol round-1 review findings."""

    def test_numeric_group_reserves_a_slot(self):
        pol, commit = self.approved(workflow("Numeric", "concurrency: 123\n"), "numeric.yml")
        first, second = self.run_once(pol, commit), self.run_once(pol, commit)
        self.assertEqual(self.slot(first).status, "holding")
        self.assertEqual(self.slot(second).status, "pending")
        self.assertEqual(self.rows(second), [])

    def test_pending_job_group_enforces_the_run_deadline(self):
        long_pool = actions_workers.enroll_pool(
            name="long-pool",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=self.pool.image_digest,
            enabled=True,
            job_timeout_seconds=21600,
            run_timeout_seconds=21600,
        )
        _sup, long_token = actions_workers.enroll_supervisor(long_pool, "sup-long", machine_id="m-durable")
        holder_text = workflow("Holder", "", job_concurrency="    concurrency: shared\n")
        victim_text = workflow("Victim", "concurrency: victim\n", job_concurrency="    concurrency: shared\n")
        pol1, commit1 = self.approved(holder_text, "holder.yml")
        pol2, commit2 = self.approved(victim_text, "victim.yml")
        # The holder runs in the long pool, the victim in the default two-hour pool.
        self.pool.enabled = False
        self.pool.save(update_fields=["enabled"])
        holder = self.run_once(pol1, commit1)
        self.pool.enabled = True
        self.pool.save(update_fields=["enabled"])
        victim = self.run_once(pol2, commit2)
        self.assertEqual(self.slot(victim, self.rows(victim)[0]).status, "pending")
        with override_settings(ACTIONS_ENABLED=True):
            claimed = self.poll(long_token, "sc-holder")
            self.assertEqual(ActionJob.objects.get(pk=claimed["job_pk"]).attempt_id, holder.pk)
            self.observe(long_token, claimed, "sc-holder", [])
        later = concurrency.run_started_at(victim) + timedelta(seconds=self.pool.run_timeout_seconds + 1)
        # The holder's heartbeats keep its lease alive throughout.
        JobAttempt.objects.filter(claim_id=claimed["claim_id"]).update(lease_expires_at=later + timedelta(seconds=30))
        with override_settings(ACTIONS_ENABLED=True), mock.patch(
            "django.utils.timezone.now", return_value=later
        ), self.captureOnCommitCallbacks(execute=True):
            summary = actions_workers.reconcile()
        self.assertEqual(summary["timed_out_waiting"], 1)
        job = self.rows(victim)[0]
        self.assertEqual((job.status, job.reason), ("failed", "run_timeout"))
        self.assertEqual(self.slot(victim, job).status, "cancelled")
        self.assertEqual(self.state(victim)[0], "failed")
        # Its workflow group is released once the run has finished.
        self.assertEqual(self.slot(victim).status, "released")

    def test_cancel_during_cleaning_keeps_the_group_reason(self):
        pol, commit = self.approved(SINGLE.replace("${{ github.ref_name }}", ""), "original.yml")
        now_pol, now_commit = self.approved(CANCELLING, "cancel.yml")
        first = self.run_once(pol, commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, "sc-clean")
            self.observe(self.token, claimed, "sc-clean", [("cleanup_proof", CLEAN)])
        self.assertEqual(self.rows(first)[0].status, "cleaning")
        second = self.run_once(now_pol, now_commit)
        with override_settings(ACTIONS_ENABLED=True), self.captureOnCommitCallbacks(execute=True):
            resp = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/observe",
                {
                    "sequence": 3,
                    "message_id": "clean-complete",
                    "kind": "complete",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-durable",
                    "scope_id": "sc-clean",
                    "payload": {},
                },
            )
            self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.state(first), ("cancelled", "concurrency_cancelled"))
        self.assertEqual(self.slot(second).status, "holding")

    def test_sweep_reaches_an_orphan_behind_live_holders(self):
        pol, commit = self.approved(workflow("Distinct", "concurrency: group-${{ github.run_id }}\n"), "distinct.yml")
        runs = [self.run_once(pol, commit) for _ in range(5)]
        victim = runs[-1]
        with mock.patch.object(concurrency, "release_finished"), transaction.atomic():
            from hosting.actions import graph as actions_graph

            actions_graph.cancel_job(self.rows(victim)[0], timezone.now(), "cancelled")
            actions_graph.refresh_attempt(victim)
        self.assertEqual(self.slot(victim).status, "holding")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(concurrency.sweep(limit=1), 1)
        self.assertEqual(self.slot(victim).status, "released")


class ActionsM5ConcurrencyRound2Tests(ConcurrencyHelpers, LandingCase):
    """Regression for the M5b Sol round-2 review finding."""

    def test_deadline_scan_is_not_filled_by_runs_that_started_late(self):
        from hosting.actions import graph as actions_graph

        now = timezone.now()
        long_pool = actions_workers.enroll_pool(
            name="long-pool",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=self.pool.image_digest,
            enabled=True,
            job_timeout_seconds=21600,
            run_timeout_seconds=21600,
        )
        _sup, long_token = actions_workers.enroll_supervisor(long_pool, "sup-long", machine_id="m-durable")
        shared = "    concurrency:\n      group: shared\n      queue: max\n"
        holder_pol, holder_commit = self.approved(workflow("Holder", "", job_concurrency=shared), "holder.yml")
        self.pool.enabled = False
        self.pool.save(update_fields=["enabled"])
        with mock.patch("django.utils.timezone.now", return_value=now - timedelta(hours=5)), override_settings(
            ACTIONS_ENABLED=True
        ):
            self.run_once(holder_pol, holder_commit)
            claimed = self.poll(long_token, "sc-holder")
            self.observe(long_token, claimed, "sc-holder", [])
        self.pool.enabled = True
        self.pool.save(update_fields=["enabled"])
        # Four runs created four hours ago acquire their workflow groups only now, so their
        # deadlines are far off; they sort ahead of the overdue victim by creation time.
        owners, late = [], []
        for i in range(4):
            pol, commit = self.approved(
                workflow("Late", f"concurrency: late-{i}\n", job_concurrency=shared), f"late-{i}.yml"
            )
            with mock.patch("django.utils.timezone.now", return_value=now - timedelta(hours=4, seconds=1)):
                owners.append(self.run_once(pol, commit))
            with mock.patch("django.utils.timezone.now", return_value=now - timedelta(hours=4)):
                late.append(self.run_once(pol, commit))
        victim_pol, victim_commit = self.approved(
            workflow("Victim", "concurrency: victim-${{ github.run_id }}\n", job_concurrency=shared), "victim.yml"
        )
        with mock.patch("django.utils.timezone.now", return_value=now - timedelta(hours=2, seconds=1)):
            victim = self.run_once(victim_pol, victim_commit)
        with mock.patch("django.utils.timezone.now", return_value=now), self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                for owner in owners:
                    actions_graph.request_run_cancel(owner, now)
                    actions_graph.refresh_attempt(owner)
        self.assertTrue(all(concurrency.run_started_at(a) == now for a in late))
        self.assertEqual(self.slot(victim, self.rows(victim)[0]).status, "pending")
        JobAttempt.objects.filter(claim_id=claimed["claim_id"]).update(lease_expires_at=now + timedelta(seconds=30))
        with override_settings(ACTIONS_ENABLED=True), mock.patch(
            "django.utils.timezone.now", return_value=now
        ), self.captureOnCommitCallbacks(execute=True):
            actions_workers.reconcile(limit=1)
        job = self.rows(victim)[0]
        self.assertEqual((job.status, job.reason), ("failed", "run_timeout"))
