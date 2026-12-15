"""M2 Actions tests: manual dispatch, Linux supervisor confinement, leases, permits, logs, recovery, and SQL guards."""

import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone

from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionAttempt,
    ActionJob,
    ActionLogChunk,
    ActionObservation,
    ActionPool,
    ActionQuarantine,
    ActionRun,
    JobAttempt,
)

from .base import git
from .test_landing import LandingCase
from .test_reviews import key

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

IMAGE_DIGEST = "sha256:" + ("a" * 64)

M2_SHELL_WORKFLOW = """name: M2 Linux Shell
on:
  workflow_dispatch:
    inputs:
      greeting:
        type: string
        required: true
      retries:
        type: string
        required: false
jobs:
  run-shell:
    runs-on: ubuntu-latest
    steps:
      - id: init
        name: Initialize shared workspace and check isolation
        run: |
          test ! -f /workspace/shared.txt
          echo "hello ${{ inputs.greeting }}" > /workspace/shared.txt
          echo "SHARED_VAR=from-env" >> "$GITHUB_ENV"
          echo "greeting=${{ inputs.greeting }}" >> "$GITHUB_OUTPUT"
          echo "::add-mask::SUPER_SECRET_42"
          echo "token=SUPER_SECRET_42"
          printf '\\033[31mred-ansi\\033[0m\\n'
          routes=$(wc -l < /proc/net/route)
          test "$routes" -le 1
      - id: verify
        name: Read shared workspace and env
        run: |
          cat /workspace/shared.txt
          echo "env=$SHARED_VAR out=${{ steps.init.outputs.greeting }}"
      - id: tolerated
        name: Tolerated failure
        continue-on-error: true
        run: |
          echo "failing softly"
          exit 7
      - id: skipped
        name: Conditional skip
        if: ${{ false }}
        run: |
          echo "should never execute"
"""

M2_TWO_STEP_WORKFLOW = """name: M2 Two Step
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - id: one
        name: Step one
        run: echo step-one
      - id: two
        name: Step two
        run: echo step-two
"""

M2_UNSUPPORTED_USES_WORKFLOW = """name: Uses Action
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262
"""


def _valid_enforcement():
    return {
        "cgroup_v2": True,
        "swap_zero": True,
        "network_deny": True,
        "pids_max": 256,
        "memory_mib": 1024,
        "vcpus": 2,
    }


class ActionsM2ControlPlaneTests(LandingCase):
    def setUp(self):
        super().setUp()
        self.owner_user = User.objects.get(username="lab")
        self.member_user = User.objects.get(username="alex")
        self.actions_url = self.url + "/actions"
        self.work_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(self.work_dir, "clone", str(self.bare), "work")
        self.work = self.work_dir / "work"
        git(self.work, "config", "user.name", "Owner")
        git(self.work, "config", "user.email", "owner@example.test")

    def commit_files(self, files, message="commit"):
        for rel, content in files.items():
            target = self.work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", message)
        git(self.work, "push", "origin", "HEAD:refs/heads/main")
        return git(self.work, "rev-parse", "HEAD").strip()

    def approve(self, path, ref="main", version=0):
        resp = self.owner.post(
            self.actions_url + "/approve",
            json.dumps({"path": path, "ref": ref, "version": str(version), "request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def dispatch(self, policy_id, *, ref="main", inputs=None, req_id=None, client=None):
        return (client or self.member).post(
            f"{self.actions_url}/{policy_id}/dispatch",
            json.dumps({"ref": ref, "inputs": inputs or {}, "request_id": req_id or key()}),
            content_type="application/json",
        )

    def enroll_pool_and_sup(self, *, enabled=True, repos=None):
        pool = actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk] if repos is None else repos,
            image_digest=IMAGE_DIGEST,
            enabled=enabled,
        )
        sup, token = actions_workers.enroll_supervisor(pool, "sup-1")
        return pool, sup, token

    def sup_post(self, token, path, payload):
        return self.client.post(
            path,
            json.dumps(payload),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

    def test_execution_disabled_by_default_and_typed_dispatch_replay(self):
        c1 = self.commit_files({".github/workflows/m2.yml": M2_SHELL_WORKFLOW}, "add m2")
        pol = self.approve(".github/workflows/m2.yml", c1)
        _pool, _sup, sup_token = self.enroll_pool_and_sup()

        # Default ACTIONS_ENABLED=False refuses dispatch and supervisor poll cleanly
        self.assertEqual(self.dispatch(pol["id"], inputs={"greeting": "world"}).status_code, 409)
        poll_off = self.sup_post(
            sup_token,
            "/api/v1/actions/supervisor/poll",
            {
                "machine_id": "m1",
                "scope_id": "s1",
                "image_digest": IMAGE_DIGEST,
                "protocol_version": 1,
                "enforcement": _valid_enforcement(),
            },
        )
        self.assertEqual(poll_off.status_code, 200)
        self.assertIsNone(poll_off.json()["job"])
        self.assertEqual(poll_off.json()["reason"], "execution_disabled")

        with override_settings(ACTIONS_ENABLED=True):
            # Missing required input & unknown input refused
            self.assertEqual(self.dispatch(pol["id"], inputs={}).status_code, 400)
            self.assertEqual(
                self.dispatch(pol["id"], inputs={"greeting": "ok", "extra": "bad"}).status_code, 400
            )
            # Duplicate dispatch with identical request_id replays cleanly; changed payload conflicts
            rid = key()
            r1 = self.dispatch(pol["id"], inputs={"greeting": "earth"}, req_id=rid)
            self.assertEqual(r1.status_code, 200, r1.content)
            r2 = self.dispatch(pol["id"], inputs={"greeting": "earth"}, req_id=rid)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(r1.json()["id"], r2.json()["id"])
            self.assertEqual(ActionRun.objects.filter(repo=self.repo_row).count(), 1)
            r_conflict = self.dispatch(pol["id"], inputs={"greeting": "mars"}, req_id=rid)
            self.assertEqual(r_conflict.status_code, 409)
            self.assertEqual(r_conflict.json()["code"], "request_id_conflict")

            # M4+ uses-action workflow refused at M2 dispatch
            c2 = self.commit_files(
                {".github/workflows/uses.yml": M2_UNSUPPORTED_USES_WORKFLOW}, "add uses"
            )
            pol_uses = self.approve(".github/workflows/uses.yml", c2)
            r_uses = self.dispatch(pol_uses["id"], ref=c2, inputs={})
            self.assertEqual(r_uses.status_code, 400)
            self.assertEqual(r_uses.json()["code"], "actions_m2_unsupported")

            # Supervisor token cannot access repo endpoints; user token cannot access supervisor endpoints
            self.assertEqual(
                self.client.get(
                    self.actions_url + "/runs", HTTP_AUTHORIZATION=f"Bearer {sup_token}"
                ).status_code,
                401,
            )
            self.assertEqual(
                self.owner.post(
                    "/api/v1/actions/supervisor/poll",
                    json.dumps(
                        {
                            "machine_id": "m1",
                            "scope_id": "s1",
                            "image_digest": IMAGE_DIGEST,
                            "protocol_version": 1,
                            "enforcement": _valid_enforcement(),
                        }
                    ),
                    content_type="application/json",
                ).status_code,
                401,
            )

    def test_permit_dedup_delayed_logs_cancellation_conflicts_and_reconciliation(self):
        c1 = self.commit_files({".github/workflows/two.yml": M2_TWO_STEP_WORKFLOW}, "add two-step")
        pol = self.approve(".github/workflows/two.yml", c1)
        pool, sup, sup_token = self.enroll_pool_and_sup()

        with override_settings(ACTIONS_ENABLED=True):
            # 1. Cancel before permit transitions immediately to cancelled
            r_cancel_early = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            c_early = self.member.post(
                f"{self.actions_url}/runs/{r_cancel_early['id']}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(c_early.status_code, 200, c_early.content)
            self.assertEqual(c_early.json()["status"], "cancelled")

            # 2. Unenforced limits and wrong image digest are rejected at poll
            bad_enf = _valid_enforcement()
            bad_enf["network_deny"] = False
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m1",
                        "scope_id": "s1",
                        "image_digest": IMAGE_DIGEST,
                        "protocol_version": 1,
                        "enforcement": bad_enf,
                    },
                ).status_code,
                400,
            )
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m1",
                        "scope_id": "s1",
                        "image_digest": "sha256:" + ("f" * 64),
                        "protocol_version": 1,
                        "enforcement": _valid_enforcement(),
                    },
                ).status_code,
                409,
            )

            # 3. Dispatch, claim, test single-use permit replay + refusal, hidden logs during run, dedup, and missing cleanup
            run = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            claimed = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-main",
                    "scope_id": "sc-1",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
            cid = claimed["claim_id"]
            digest = claimed["job_digest"]

            # Same message_id replays identical permit; different message_id refuses a second permit
            p1 = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": "pm-1"}
            )
            self.assertEqual(p1.status_code, 200)
            p1_replay = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": "pm-1"}
            )
            self.assertEqual(p1_replay.status_code, 200)
            self.assertEqual(p1.json()["permit_id"], p1_replay.json()["permit_id"])
            self.assertTrue(p1_replay.json()["replayed"])
            p2_diff = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": "pm-2"}
            )
            self.assertEqual(p2_diff.status_code, 409)

            def obs(seq, mid, kind, payload):
                return self.sup_post(
                    sup_token,
                    f"/api/v1/actions/supervisor/claims/{cid}/observe",
                    {
                        "sequence": seq,
                        "message_id": mid,
                        "kind": kind,
                        "job_digest": digest,
                        "machine_id": "m-main",
                        "scope_id": "sc-1",
                        "payload": payload,
                    },
                )

            self.assertEqual(obs(1, "m1", "launch_ack", {"permit_id": p1.json()["permit_id"]}).status_code, 200)
            self.assertEqual(obs(2, "m2", "step_start", {"ordinal": 1, "phase": "main"}).status_code, 200)
            self.assertEqual(
                obs(3, "m3", "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0, "log": "secret-log-line\n"}).status_code,
                200,
            )
            # Duplicate frame deduplicates cleanly
            dup = obs(3, "m3", "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0, "log": "secret-log-line\n"})
            self.assertEqual(dup.status_code, 200)
            self.assertTrue(dup.json()["deduplicated"])

            # Status during execution hides unpublished logs; /logs returns 409
            running_status = self.member.get(f"{self.actions_url}/runs/{run['id']}").json()
            self.assertEqual(running_status["status"], "running")
            self.assertFalse(running_status["latest_attempt"]["jobs"][0]["logs_available"])
            self.assertEqual(
                self.member.get(f"{self.actions_url}/runs/{run['id']}/logs").status_code, 409
            )

            # Complete WITHOUT cleanup_proof -> recovery_required + quarantined resource (cannot forge success!)
            self.assertEqual(obs(4, "m4", "step_start", {"ordinal": 2, "phase": "main"}).status_code, 200)
            self.assertEqual(obs(5, "m5", "step_end", {"ordinal": 2, "phase": "main", "exit_code": 0, "log": "done\n"}).status_code, 200)
            no_clean = obs(6, "m6", "complete", {"claimed_status": "success"})
            self.assertEqual(no_clean.status_code, 200)
            self.assertEqual(no_clean.json()["job_status"], "recovery_required")
            self.assertTrue(
                ActionQuarantine.objects.filter(
                    pool=pool, machine_id="m-main", scope_id="sc-1", resolved_at__isnull=True
                ).exists()
            )
            # Quarantined machine/scope cannot poll again
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m-main",
                        "scope_id": "sc-1",
                        "image_digest": IMAGE_DIGEST,
                        "protocol_version": 1,
                        "enforcement": _valid_enforcement(),
                    },
                ).status_code,
                409,
            )

            # Resolve recovery requires verified cleanup
            job_obj = ActionJob.objects.get(attempt__run_id=run["id"])
            with self.assertRaises(Exception):
                actions_workers.resolve_recovery(job_obj.pk, cleanup_verified=False)
            actions_workers.resolve_recovery(job_obj.pk, cleanup_verified=True, outcome="failed")
            job_obj.refresh_from_db()
            self.assertEqual(job_obj.status, "failed")
            self.assertIsNotNone(job_obj.published_at)

            # 4. Log expiry enforced on read (410) and purged by reconcile_actions with execution disabled
            past = timezone.now() - timedelta(seconds=5)
            ActionJob.objects.filter(pk=job_obj.pk).update(log_expires_at=past)
            ActionLogChunk.objects.filter(job=job_obj).update(expires_at=past)
            self.assertEqual(
                self.member.get(f"{self.actions_url}/runs/{run['id']}/logs").status_code, 410
            )

        # 5. Stale lease fencing & log purge run cleanly EVEN WITH ACTIONS_ENABLED=False!
        with override_settings(ACTIONS_ENABLED=True):
            run_stale = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            stale_claim = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-stale",
                    "scope_id": "sc-stale",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
        JobAttempt.objects.filter(claim_id=stale_claim["claim_id"]).update(
            lease_expires_at=timezone.now() - timedelta(seconds=10)
        )
        # Reconcile runs with ACTIONS_ENABLED=False (default!)
        out = io.StringIO()
        call_command("reconcile_actions", stdout=out)
        rec = json.loads(out.getvalue())
        self.assertEqual(rec["fenced_claims"], 1)
        self.assertGreaterEqual(rec["purged_log_chunks"], 1)
        self.assertEqual(
            JobAttempt.objects.get(claim_id=stale_claim["claim_id"]).status, "fenced"
        )
        self.assertEqual(
            ActionJob.objects.get(attempt__run_id=run_stale["id"]).status, "recovery_required"
        )
        self.assertTrue(
            all(c.purged and c.content == "" for c in ActionLogChunk.objects.filter(job=job_obj))
        )

    def test_cancel_during_run_missing_step_conflict_and_dispatch_command(self):
        c1 = self.commit_files({".github/workflows/two.yml": M2_TWO_STEP_WORKFLOW}, "add two-step")
        pol = self.approve(".github/workflows/two.yml", c1)
        pool, _sup, sup_token = self.enroll_pool_and_sup()

        with override_settings(ACTIONS_ENABLED=True):
            # 1. Cancel while running -> cancelling, heartbeat relays cancel_requested, terminal after cleanup_proof
            out = io.StringIO()
            call_command(
                "dispatch_actions",
                self.repo_row.pk,
                pol["id"],
                "--actor",
                self.owner_user.username,
                "--ref",
                c1,
                stdout=out,
            )
            dispatched = json.loads(out.getvalue())
            self.assertEqual(dispatched["count"], 1)
            run_id = dispatched["dispatched_run_ids"][0]

            claimed = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-cancel",
                    "scope_id": "sc-cancel",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
            cid = claimed["claim_id"]
            p1 = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": "cp1"}
            ).json()
            self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": 1,
                    "message_id": "co1",
                    "kind": "launch_ack",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-cancel",
                    "scope_id": "sc-cancel",
                    "payload": {"permit_id": p1["permit_id"]},
                },
            )
            canc = self.member.post(
                f"{self.actions_url}/runs/{run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(canc.status_code, 200)
            self.assertEqual(canc.json()["status"], "cancelling")

            hb = self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{cid}/heartbeat",
                {"message_id": "hb-1"},
            )
            self.assertEqual(hb.status_code, 200)
            self.assertTrue(hb.json()["cancel_requested"])

            self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": 2,
                    "message_id": "co2",
                    "kind": "cleanup_proof",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-cancel",
                    "scope_id": "sc-cancel",
                    "payload": {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0},
                },
            )
            done = self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{cid}/observe",
                {
                    "sequence": 3,
                    "message_id": "co3",
                    "kind": "complete",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-cancel",
                    "scope_id": "sc-cancel",
                    "payload": {},
                },
            )
            self.assertEqual(done.status_code, 200)
            self.assertEqual(done.json()["job_status"], "cancelled")

            # 2. Omitting expected step 2 on complete enters recovery_required (forged success refused)
            run2 = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            c2 = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-omit",
                    "scope_id": "sc-omit",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
            p2 = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{c2['claim_id']}/permit", {"message_id": "op1"}
            ).json()

            def obs2(seq, mid, kind, payload):
                return self.sup_post(
                    sup_token,
                    f"/api/v1/actions/supervisor/claims/{c2['claim_id']}/observe",
                    {
                        "sequence": seq,
                        "message_id": mid,
                        "kind": kind,
                        "job_digest": c2["job_digest"],
                        "machine_id": "m-omit",
                        "scope_id": "sc-omit",
                        "payload": payload,
                    },
                )

            obs2(1, "om1", "launch_ack", {"permit_id": p2["permit_id"]})
            obs2(2, "om2", "step_start", {"ordinal": 1, "phase": "main"})
            obs2(3, "om3", "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0})
            obs2(4, "om4", "cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
            forged = obs2(5, "om5", "complete", {"claimed_status": "success"})
            self.assertEqual(forged.status_code, 200)
            self.assertEqual(forged.json()["job_status"], "recovery_required")
            job2 = ActionJob.objects.get(attempt__run_id=run2["id"])
            actions_workers.resolve_recovery(job2.pk, cleanup_verified=True, outcome="failed")

            # 3. Conflicting observation at an existing sequence enters recovery_required + 409
            run3 = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            c3 = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-conf",
                    "scope_id": "sc-conf",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
            p3 = self.sup_post(
                sup_token, f"/api/v1/actions/supervisor/claims/{c3['claim_id']}/permit", {"message_id": "fp1"}
            ).json()
            self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{c3['claim_id']}/observe",
                {
                    "sequence": 1,
                    "message_id": "fm1",
                    "kind": "launch_ack",
                    "job_digest": c3["job_digest"],
                    "machine_id": "m-conf",
                    "scope_id": "sc-conf",
                    "payload": {"permit_id": p3["permit_id"]},
                },
            )
            conf = self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{c3['claim_id']}/observe",
                {
                    "sequence": 1,
                    "message_id": "fm-evil",
                    "kind": "launch_ack",
                    "job_digest": c3["job_digest"],
                    "machine_id": "m-conf",
                    "scope_id": "sc-conf",
                    "payload": {"permit_id": p3["permit_id"], "tampered": True},
                },
            )
            self.assertEqual(conf.status_code, 409)
            self.assertEqual(
                ActionJob.objects.get(attempt__run_id=run3["id"]).status, "recovery_required"
            )
            self.assertTrue(
                ActionQuarantine.objects.filter(
                    pool=pool, machine_id="m-conf", resolved_at__isnull=True
                ).exists()
            )

    def test_m2_sqlite_triggers_reject_invalid_mutations(self):
        c1 = self.commit_files({".github/workflows/two.yml": M2_TWO_STEP_WORKFLOW}, "add two")
        pol = self.approve(".github/workflows/two.yml", c1)
        _pool, _sup, sup_token = self.enroll_pool_and_sup()
        with override_settings(ACTIONS_ENABLED=True):
            run = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            claimed = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-sql",
                    "scope_id": "sc-sql",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(),
                },
            ).json()["job"]
            p1 = self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/permit",
                {"message_id": "sql-p1"},
            ).json()
            self.sup_post(
                sup_token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/observe",
                {
                    "sequence": 1,
                    "message_id": "sql-o1",
                    "kind": "launch_ack",
                    "job_digest": claimed["job_digest"],
                    "machine_id": "m-sql",
                    "scope_id": "sc-sql",
                    "payload": {"permit_id": p1["permit_id"]},
                },
            )

        job = ActionJob.objects.get(attempt__run_id=run["id"])
        claim = JobAttempt.objects.get(claim_id=claimed["claim_id"])
        obs = ActionObservation.objects.get(claim=claim, sequence=1)

        for sql, params in (
            ("DELETE FROM hosting_actionjob WHERE id=?", (job.pk,)),
            ("UPDATE hosting_actionjob SET published_at=CURRENT_TIMESTAMP WHERE id=?", (job.pk,)),
            ("DELETE FROM hosting_jobattempt WHERE id=?", (claim.pk,)),
            ("UPDATE hosting_jobattempt SET permit_id=? WHERE id=?", ("0" * 32, claim.pk)),
            ("UPDATE hosting_actionobservation SET kind='complete' WHERE id=?", (obs.pk,)),
            ("DELETE FROM hosting_actionobservation WHERE id=?", (obs.pk,)),
        ):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql, params)


class ActionsM2EndToEndLinuxSupervisorTests(unittest.TestCase):
    """Real end-to-end Linux confined execution via workers/actions/supervisor.py against live Waitress HTTP."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        os.chmod(self.scratch, 0o700)
        self.backend_dir = Path(__file__).resolve().parents[2]
        self.env = {
            **os.environ,
            "GIT_PLATFORM_DATA": str(self.root),
            "GIT_PLATFORM_ACTIONS_ENABLED": "1",
        }
        self.http = build_opener(ProxyHandler({}))
        self._manage("migrate", "--noinput")
        self._manage("create_user", "owner", "--password-stdin", stdin="owner-password-123\n")
        self.token = self._manage("issue_token", "owner")
        self._start_server()

        code, repo = self._post("/api/v1/repos", {"name": "e2e-actions"})
        self.assertEqual(code, 200, repo)
        self.repo_id = repo["id"]
        self.actions_url = f"/api/v1/repos/{self.repo_id}/actions"

        enrolled = json.loads(
            self._manage(
                "enroll_actions_pool",
                "linux-e2e",
                "--image-digest",
                IMAGE_DIGEST,
                "--labels",
                "ubuntu-latest",
                "--repos",
                str(self.repo_id),
                "--enable",
                "--supervisor",
                "sup-e2e",
            )
        )
        self.sup_token = enrolled["token"]

        work_parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        git(work_parent, "clone", str(self.root / "repos" / f"{self.repo_id}.git"), "work")
        work = work_parent / "work"
        git(work, "config", "user.name", "Owner")
        git(work, "config", "user.email", "owner@example.test")
        (work / ".github/workflows").mkdir(parents=True)
        (work / ".github/workflows/m2.yml").write_text(M2_SHELL_WORKFLOW)
        git(work, "add", "-A")
        git(work, "commit", "-m", "add m2 shell workflow")
        git(work, "push", "origin", "HEAD:refs/heads/main")

    def _manage(self, *args, stdin=None):
        result = subprocess.run(
            [sys.executable, str(self.backend_dir / "manage.py"), *args],
            cwd=self.backend_dir,
            env=self.env,
            input=stdin,
            text=True,
            capture_output=True,
            check=True,
            timeout=30,
        )
        return result.stdout.strip()

    def _start_server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.origin = f"http://127.0.0.1:{port}"
        self.server = subprocess.Popen(
            [sys.executable, str(self.backend_dir / "manage.py"), "serve", "--port", str(port)],
            cwd=self.backend_dir,
            env=self.env,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self._stop_server)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and self.server.poll() is None:
            try:
                with self.http.open(self.origin + "/api/v1/actions/manifest", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except URLError:
                time.sleep(0.05)
        self.fail("Loopback server did not start")

    def _stop_server(self):
        if self.server.poll() is None:
            os.killpg(self.server.pid, signal.SIGTERM)
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(self.server.pid, signal.SIGKILL)
                self.server.wait(timeout=5)

    def _post(self, path, payload):
        req = Request(
            self.origin + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"},
            method="POST",
        )
        try:
            with self.http.open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def _get(self, path):
        req = Request(self.origin + path, headers={"Authorization": f"Bearer {self.token}"})
        try:
            with self.http.open(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_real_linux_supervisor_end_to_end_and_fresh_rerun_workspace(self):
        from workers.actions.supervisor import run_once

        code, pol = self._post(
            self.actions_url + "/approve",
            {"path": ".github/workflows/m2.yml", "ref": "main", "version": "0", "request_id": key()},
        )
        self.assertEqual(code, 200, pol)

        code, run = self._post(
            f"{self.actions_url}/{pol['id']}/dispatch",
            {"ref": "main", "inputs": {"greeting": "linux-m2"}, "request_id": key()},
        )
        self.assertEqual(code, 200, run)

        # Execute real confined job inside systemd-run cgroup v2 + bwrap --unshare-all
        outcome1 = run_once(
            base_url=self.origin,
            token=self.sup_token,
            image_digest=IMAGE_DIGEST,
            scratch_root=self.scratch,
            machine_id="host-e2e",
        )
        self.assertTrue(outcome1["claimed"], outcome1)
        self.assertEqual(outcome1["result"]["job_status"], "succeeded", outcome1)
        # Disposable workspace directory must be completely removed
        self.assertEqual(list(self.scratch.iterdir()), [])

        code, detail = self._get(f"{self.actions_url}/runs/{run['id']}")
        self.assertEqual(code, 200)
        self.assertEqual(detail["status"], "succeeded")
        job = detail["latest_attempt"]["jobs"][0]
        self.assertTrue(job["cleanup_verified"])
        self.assertTrue(job["logs_available"])
        steps = {s["step_id"]: s for s in job["steps"]}
        self.assertEqual(steps["init"]["conclusion"], "success")
        self.assertEqual(steps["init"]["outputs"]["greeting"], "linux-m2")
        self.assertEqual(steps["verify"]["conclusion"], "success")
        self.assertEqual(steps["tolerated"]["outcome"], "failure")
        self.assertEqual(steps["tolerated"]["conclusion"], "success")
        self.assertEqual(steps["skipped"]["status"], "skipped")

        code, logs = self._get(f"{self.actions_url}/runs/{run['id']}/logs")
        self.assertEqual(code, 200, logs)
        combined = "\n".join(c["content"] for c in logs["chunks"])
        self.assertIn("hello linux-m2", combined)
        self.assertIn("env=from-env out=linux-m2", combined)
        self.assertIn("token=***", combined)
        self.assertNotIn("SUPER_SECRET_42", combined)
        self.assertNotIn("::add-mask::", combined)
        self.assertIn("red-ansi", combined)
        self.assertNotIn("\x1b[", combined)

        # Full rerun must get a brand-new empty workspace (step 1 asserts `test ! -f /workspace/shared.txt`)
        code, rerun_resp = self._post(
            f"{self.actions_url}/runs/{run['id']}/rerun", {"request_id": key()}
        )
        self.assertEqual(code, 200, rerun_resp)
        self.assertEqual(rerun_resp["attempt_count"], 2)

        outcome2 = run_once(
            base_url=self.origin,
            token=self.sup_token,
            image_digest=IMAGE_DIGEST,
            scratch_root=self.scratch,
            machine_id="host-e2e",
        )
        self.assertTrue(outcome2["claimed"], outcome2)
        self.assertEqual(outcome2["result"]["job_status"], "succeeded", outcome2)
        self.assertEqual(list(self.scratch.iterdir()), [])
