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
    ActionStep,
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

M2_CONDITIONAL_SKIP_WORKFLOW = """name: Conditional Skips
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - id: s1
        name: Non-linux skip
        if: runner.os != 'Linux'
        run: echo never
      - id: s2
        name: Dynamic env skip
        if: env.DYNAMIC_FLAG == 'yes'
        run: echo never
      - id: s3
        name: Linux must run
        if: runner.os == 'Linux'
        run: echo must-run
"""

M2_JOB_IF_WORKFLOW = """name: Job If
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    if: ${{ false }}
    steps:
      - name: Never
        run: echo never
"""


def _valid_enforcement(*, memory_mib=1024, pids_max=256, scratch_mib=1024):
    return {
        "cgroup_v2": True,
        "swap_zero": True,
        "io_controller": True,
        "scratch_enforced": True,
        "effective_limits_verified": True,
        "network_deny": True,
        "pids_max": pids_max,
        "memory_mib": memory_mib,
        "scratch_mib": scratch_mib,
        "vcpus": 2,
    }


def _valid_cleanup_proof(machine_id, scope_id, verified_by="ops-reconciler"):
    return {
        "machine_id": machine_id,
        "scope_id": scope_id,
        "workspace_removed": True,
        "scope_stopped": True,
        "residual_processes": 0,
        "verified_by": verified_by,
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

    def enroll_pool_and_sup(
        self,
        *,
        name="linux-default",
        sup_name="sup-1",
        machine_id="m-durable",
        enabled=True,
        repos=None,
        memory_mib=4096,
        scratch_mib=16384,
        job_timeout_seconds=1800,
        setup_timeout_seconds=120,
        cleanup_timeout_seconds=60,
    ):
        pool = actions_workers.enroll_pool(
            name=name,
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk] if repos is None else repos,
            image_digest=IMAGE_DIGEST,
            enabled=enabled,
            memory_mib=memory_mib,
            scratch_mib=scratch_mib,
            job_timeout_seconds=job_timeout_seconds,
            setup_timeout_seconds=setup_timeout_seconds,
            cleanup_timeout_seconds=cleanup_timeout_seconds,
        )
        sup, token = actions_workers.enroll_supervisor(pool, sup_name, machine_id=machine_id)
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
                "machine_id": "m-durable",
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

            # An unreviewed remote uses-action bundle is refused at dispatch; a false job-level
            # `if:` skips the job (M5 job graph) and the run succeeds without any claim.
            c2 = self.commit_files(
                {".github/workflows/uses.yml": M2_UNSUPPORTED_USES_WORKFLOW}, "add uses"
            )
            pol_uses = self.approve(".github/workflows/uses.yml", c2)
            r_uses = self.dispatch(pol_uses["id"], ref=c2, inputs={})
            self.assertEqual(r_uses.status_code, 409)
            self.assertEqual(r_uses.json()["code"], "actions_bundle_unreviewed")

            c3 = self.commit_files(
                {".github/workflows/job-if.yml": M2_JOB_IF_WORKFLOW}, "add job-if"
            )
            pol_if = self.approve(".github/workflows/job-if.yml", c3)
            r_if = self.dispatch(pol_if["id"], ref=c3, inputs={})
            self.assertEqual(r_if.status_code, 200, r_if.content)
            skipped_run = ActionRun.objects.get(pk=r_if.json()["id"])
            skipped_attempt = skipped_run.attempts.get()
            self.assertEqual(skipped_attempt.status, "succeeded")
            skipped_job = skipped_attempt.jobs.get()
            self.assertEqual(
                (skipped_job.status, skipped_job.conclusion, skipped_job.reason),
                ("skipped", "skipped", "condition_false"),
            )
            self.assertFalse(skipped_job.claims.exists())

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
            for bad_field in ("network_deny", "io_controller", "scratch_enforced", "effective_limits_verified"):
                bad_enf = _valid_enforcement()
                bad_enf[bad_field] = False
                self.assertEqual(
                    self.sup_post(
                        sup_token,
                        "/api/v1/actions/supervisor/poll",
                        {
                            "machine_id": "m-durable",
                            "scope_id": "s1",
                            "image_digest": IMAGE_DIGEST,
                            "protocol_version": 1,
                            "enforcement": bad_enf,
                        },
                    ).status_code,
                    400,
                    f"expected 400 when {bad_field}=False",
                )
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m-durable",
                        "scope_id": "s1",
                        "image_digest": "sha256:" + ("f" * 64),
                        "protocol_version": 1,
                        "enforcement": _valid_enforcement(),
                    },
                ).status_code,
                409,
            )
            # Mismatched machine_id rejected
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "other-host",
                        "scope_id": "s1",
                        "image_digest": IMAGE_DIGEST,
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
                    "machine_id": "m-durable",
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
                        "machine_id": "m-durable",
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

            # Raw log text MUST NOT be duplicated in immutable ActionObservation rows
            for stored in ActionObservation.objects.values_list("payload", flat=True):
                self.assertNotIn("secret-log-line", json.dumps(stored))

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
                    pool=pool, machine_id="m-durable", scope_id="sc-1", resolved_at__isnull=True
                ).exists()
            )
            # Quarantined machine/supervisor cannot poll again EVEN with a fresh scope_id (restart)
            self.assertEqual(
                self.sup_post(
                    sup_token,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m-durable",
                        "scope_id": "sc-after-restart",
                        "image_digest": IMAGE_DIGEST,
                        "protocol_version": 1,
                        "enforcement": _valid_enforcement(),
                    },
                ).status_code,
                409,
            )

            # Resolve recovery requires structured matching cleanup_proof
            job_obj = ActionJob.objects.get(attempt__run_id=run["id"])
            with self.assertRaises(Exception):
                actions_workers.resolve_recovery(job_obj.pk, cleanup_proof={"workspace_removed": False})
            with self.assertRaises(Exception):
                actions_workers.resolve_recovery(
                    job_obj.pk,
                    cleanup_proof=_valid_cleanup_proof("m-durable", "wrong-scope"),
                )
            actions_workers.resolve_recovery(
                job_obj.pk,
                cleanup_proof=_valid_cleanup_proof("m-durable", "sc-1"),
                outcome="failed",
            )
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
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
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
                        "machine_id": "m-durable",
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
            actions_workers.resolve_recovery(
                job2.pk,
                cleanup_proof=_valid_cleanup_proof("m-durable", "sc-omit"),
                outcome="failed",
            )

            # 3. Conflicting observation at an existing sequence enters recovery_required + 409 (repeatable without 503!)
            run3 = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            c3 = self.sup_post(
                sup_token,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-durable",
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
                    "machine_id": "m-durable",
                    "scope_id": "sc-conf",
                    "payload": {"permit_id": p3["permit_id"]},
                },
            )
            for evil_id in ("fm-evil-1", "fm-evil-2"):
                conf = self.sup_post(
                    sup_token,
                    f"/api/v1/actions/supervisor/claims/{c3['claim_id']}/observe",
                    {
                        "sequence": 1,
                        "message_id": evil_id,
                        "kind": "launch_ack",
                        "job_digest": c3["job_digest"],
                        "machine_id": "m-durable",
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
                    pool=pool, machine_id="m-durable", resolved_at__isnull=True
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
                    "machine_id": "m-durable",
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
            for seq, mid, kind, payload in (
                (1, "sql-o1", "launch_ack", {"permit_id": p1["permit_id"]}),
                (2, "sql-o2", "step_start", {"ordinal": 1, "phase": "main"}),
                (3, "sql-o3", "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0}),
            ):
                self.sup_post(
                    sup_token,
                    f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/observe",
                    {
                        "sequence": seq,
                        "message_id": mid,
                        "kind": kind,
                        "job_digest": claimed["job_digest"],
                        "machine_id": "m-durable",
                        "scope_id": "sc-sql",
                        "payload": payload,
                    },
                )

        job = ActionJob.objects.get(attempt__run_id=run["id"])
        claim = JobAttempt.objects.get(claim_id=claimed["claim_id"])
        obs = ActionObservation.objects.get(claim=claim, sequence=1)
        step = ActionStep.objects.get(claim=claim, ordinal=1)

        for sql, params in (
            ("DELETE FROM hosting_actionjob WHERE id=?", (job.pk,)),
            ("UPDATE hosting_actionjob SET published_at=CURRENT_TIMESTAMP WHERE id=?", (job.pk,)),
            ("UPDATE hosting_actionjob SET pool_policy_revision=? WHERE id=?", ("0" * 64, job.pk)),
            ("DELETE FROM hosting_jobattempt WHERE id=?", (claim.pk,)),
            ("UPDATE hosting_jobattempt SET permit_id=? WHERE id=?", ("0" * 32, claim.pk)),
            ("UPDATE hosting_actionobservation SET kind='complete' WHERE id=?", (obs.pk,)),
            ("DELETE FROM hosting_actionobservation WHERE id=?", (obs.pk,)),
            ("UPDATE hosting_actionstep SET conclusion='failure' WHERE id=?", (step.pk,)),
            ("DELETE FROM hosting_actionstep WHERE id=?", (step.pk,)),
        ):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with transaction.atomic(), connection.cursor() as cur:
                    cur.execute(sql, params)

    def test_step_evidence_cancel_before_permit_pool_isolation_starvation_and_deadlines(self):
        c1 = self.commit_files({".github/workflows/two.yml": M2_TWO_STEP_WORKFLOW}, "add two")
        pol = self.approve(".github/workflows/two.yml", c1)
        pool_a, _sup_a, tok_a = self.enroll_pool_and_sup(
            name="pool-a",
            sup_name="sup-a",
            machine_id="m-a",
            memory_mib=2048,
            job_timeout_seconds=10,
            setup_timeout_seconds=10,
            cleanup_timeout_seconds=5,
        )

        with override_settings(ACTIONS_ENABLED=True):
            # 1. Cancel between claim and permit cleanly returns 409 actions_permit_denied (not actions_claim_not_leased)
            run_pre = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            pre_claim = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-pre",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()["job"]
            canc = self.member.post(
                f"{self.actions_url}/runs/{run_pre['id']}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(canc.status_code, 200)
            self.assertEqual(canc.json()["status"], "cancelled")
            perm_denied = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{pre_claim['claim_id']}/permit",
                {"message_id": "pre-pm"},
            )
            self.assertEqual(perm_denied.status_code, 409)
            self.assertEqual(perm_denied.json()["code"], "actions_permit_denied")

            # 2. Permit replay MUST revalidate current pool & eligibility (disabled pool OR removed eligible_repos blocks replay)
            run_rep = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            rep_claim = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-rep",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()["job"]
            p_first = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{rep_claim['claim_id']}/permit",
                {"message_id": "rep-pm"},
            )
            self.assertEqual(p_first.status_code, 200)
            ActionPool.objects.filter(pk=pool_a.pk).update(enabled=False)
            p_replay_blocked = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{rep_claim['claim_id']}/permit",
                {"message_id": "rep-pm"},
            )
            self.assertEqual(p_replay_blocked.status_code, 409)
            self.assertEqual(p_replay_blocked.json()["code"], "actions_permit_denied")
            ActionPool.objects.filter(pk=pool_a.pk).update(enabled=True)

            # Removing eligible_repos via enroll_pool (updating policy_revision) revokes issued permit replay
            run_elig = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            elig_claim = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-elig",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()["job"]
            p_elig = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{elig_claim['claim_id']}/permit",
                {"message_id": "elig-pm"},
            )
            self.assertEqual(p_elig.status_code, 200)
            old_rev = ActionPool.objects.get(pk=pool_a.pk).policy_revision
            pool_a = actions_workers.enroll_pool(
                name="pool-a",
                labels=["ubuntu-latest"],
                eligible_repos=[],
                image_digest=IMAGE_DIGEST,
                enabled=True,
                memory_mib=2048,
                job_timeout_seconds=10,
                setup_timeout_seconds=10,
                cleanup_timeout_seconds=5,
            )
            self.assertNotEqual(pool_a.policy_revision, old_rev)
            p_elig_blocked = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{elig_claim['claim_id']}/permit",
                {"message_id": "elig-pm"},
            )
            self.assertEqual(p_elig_blocked.status_code, 409)
            self.assertEqual(p_elig_blocked.json()["code"], "actions_permit_denied")
            pool_a = actions_workers.enroll_pool(
                name="pool-a",
                labels=["ubuntu-latest"],
                eligible_repos=[self.repo_row.pk],
                image_digest=IMAGE_DIGEST,
                enabled=True,
                memory_mib=2048,
                job_timeout_seconds=10,
                setup_timeout_seconds=10,
                cleanup_timeout_seconds=5,
            )

            # 2b. Valid conditional skips (runner.os != 'Linux', dynamic env.*) succeed; false skip (runner.os == 'Linux') fails
            c_cond = self.commit_files(
                {".github/workflows/cond.yml": M2_CONDITIONAL_SKIP_WORKFLOW}, "add cond"
            )
            pol_cond = self.approve(".github/workflows/cond.yml", c_cond)
            r_cond = self.dispatch(pol_cond["id"], ref=c_cond, inputs={}).json()
            cl_cond = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-cond",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()["job"]
            pm_cond = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{cl_cond['claim_id']}/permit",
                {"message_id": "pm-cond"},
            ).json()

            def cond_obs(seq, kind, payload):
                return self.sup_post(
                    tok_a,
                    f"/api/v1/actions/supervisor/claims/{cl_cond['claim_id']}/observe",
                    {
                        "sequence": seq,
                        "message_id": f"cm-{seq}",
                        "kind": kind,
                        "job_digest": cl_cond["job_digest"],
                        "machine_id": "m-a",
                        "scope_id": "sc-cond",
                        "payload": payload,
                    },
                )

            self.assertEqual(cond_obs(1, "launch_ack", {"permit_id": pm_cond["permit_id"]}).status_code, 200)
            self.assertEqual(cond_obs(2, "step_skip", {"ordinal": 1, "phase": "main"}).status_code, 200)
            self.assertEqual(cond_obs(3, "step_skip", {"ordinal": 2, "phase": "main"}).status_code, 200)
            # Step 3 has `if: runner.os == 'Linux'` which evaluates True on Linux -> cannot be skipped!
            bad_s3 = cond_obs(4, "step_skip", {"ordinal": 3, "phase": "main"})
            self.assertEqual(bad_s3.status_code, 409)
            self.assertEqual(bad_s3.json()["code"], "actions_invalid_step_skip")
            actions_workers.resolve_recovery(
                ActionJob.objects.get(attempt__run_id=r_cond["id"]).pk,
                cleanup_proof=_valid_cleanup_proof("m-a", "sc-cond"),
                outcome="failed",
            )

            # 2c. Default machine_id in enroll_actions_pool matches supervisor.default_machine_id()
            from workers.actions.supervisor import default_machine_id as sup_default_machine_id

            out_enroll = io.StringIO()
            call_command(
                "enroll_actions_pool",
                "pool-default-mid",
                "--image-digest",
                IMAGE_DIGEST,
                "--labels",
                "ubuntu-latest",
                "--repos",
                str(self.repo_row.pk),
                "--supervisor",
                "sup-default-mid",
                stdout=out_enroll,
            )
            enrolled_default = json.loads(out_enroll.getvalue())
            self.assertEqual(enrolled_default["machine_id"], sup_default_machine_id())

            # 3. Unmatched step_end and unjustified step_skip both enter recovery_required (409)
            for mode in ("unmatched_end", "unjustified_skip", "overwrite_step"):
                r_bad = self.dispatch(pol["id"], ref=c1, inputs={}).json()
                cl = self.sup_post(
                    tok_a,
                    "/api/v1/actions/supervisor/poll",
                    {
                        "machine_id": "m-a",
                        "scope_id": f"sc-{mode}",
                        "image_digest": IMAGE_DIGEST,
                        "protocol_version": 1,
                        "enforcement": _valid_enforcement(memory_mib=1024),
                    },
                ).json()["job"]
                pm = self.sup_post(
                    tok_a,
                    f"/api/v1/actions/supervisor/claims/{cl['claim_id']}/permit",
                    {"message_id": f"pm-{mode}"},
                ).json()

                def send_obs(seq, kind, payload):
                    return self.sup_post(
                        tok_a,
                        f"/api/v1/actions/supervisor/claims/{cl['claim_id']}/observe",
                        {
                            "sequence": seq,
                            "message_id": f"m-{mode}-{seq}",
                            "kind": kind,
                            "job_digest": cl["job_digest"],
                            "machine_id": "m-a",
                            "scope_id": f"sc-{mode}",
                            "payload": payload,
                        },
                    )

                self.assertEqual(send_obs(1, "launch_ack", {"permit_id": pm["permit_id"]}).status_code, 200)
                if mode == "unmatched_end":
                    bad = send_obs(2, "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0})
                    self.assertEqual(bad.status_code, 409)
                    self.assertEqual(bad.json()["code"], "actions_unmatched_step_end")
                elif mode == "unjustified_skip":
                    bad = send_obs(2, "step_skip", {"ordinal": 1, "phase": "main"})
                    self.assertEqual(bad.status_code, 409)
                    self.assertEqual(bad.json()["code"], "actions_invalid_step_skip")
                else:
                    self.assertEqual(send_obs(2, "step_start", {"ordinal": 1, "phase": "main"}).status_code, 200)
                    self.assertEqual(send_obs(3, "step_end", {"ordinal": 1, "phase": "main", "exit_code": 1}).status_code, 200)
                    bad = send_obs(4, "step_end", {"ordinal": 1, "phase": "main", "exit_code": 0})
                    self.assertEqual(bad.status_code, 409)
                    self.assertEqual(bad.json()["code"], "actions_unmatched_step_end")

                bad_job = ActionJob.objects.get(attempt__run_id=r_bad["id"])
                self.assertEqual(bad_job.status, "recovery_required")
                actions_workers.resolve_recovery(
                    bad_job.pk,
                    cleanup_proof=_valid_cleanup_proof("m-a", f"sc-{mode}"),
                    outcome="failed",
                )

            # 4. Cross-pool isolation & pool policy revision enforcement
            pool_b, _sup_b, tok_b = self.enroll_pool_and_sup(
                name="pool-b",
                sup_name="sup-b",
                machine_id="m-b",
                memory_mib=4096,
            )
            run_iso = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            iso_job = ActionJob.objects.get(attempt__run_id=run_iso["id"])
            self.assertEqual(iso_job.pool_id, pool_a.pk)
            # pool_b cannot claim a job bound to pool_a even with matching label
            b_poll = self.sup_post(
                tok_b,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-b",
                    "scope_id": "sc-b",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=2048),
                },
            ).json()
            self.assertIsNone(b_poll["job"])

            # Mutating pool_a policy invalidates waiting job bound to old policy_revision
            actions_workers.enroll_pool(
                name="pool-a",
                labels=["ubuntu-latest"],
                eligible_repos=[self.repo_row.pk],
                image_digest=IMAGE_DIGEST,
                enabled=True,
                memory_mib=1024,
                job_timeout_seconds=10,
                setup_timeout_seconds=10,
                cleanup_timeout_seconds=5,
            )
            a_poll_after = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-a-rev",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()
            self.assertIsNone(a_poll_after["job"])
            iso_job.refresh_from_db()
            self.assertEqual(iso_job.status, "cancelled")
            self.assertEqual(iso_job.reason, "pool_policy_changed")
            rerun_changed = self.member.post(
                f"{self.actions_url}/runs/{run_iso['id']}/rerun",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(rerun_changed.status_code, 409)
            self.assertEqual(rerun_changed.json()["code"], "actions_pool_policy_changed")

            # 5. Pool starvation prevention: 20 older waiting jobs on another pool never starve pool-a
            # Create a second repo bound exclusively to pool_b
            repo2_resp = self.owner.post(
                "/api/v1/repos",
                json.dumps({"name": "other-starve-repo"}),
                content_type="application/json",
            )
            self.assertEqual(repo2_resp.status_code, 200, repo2_resp.content)
            repo2_id = repo2_resp.json()["id"]
            ActionPool.objects.filter(pk=pool_b.pk).update(eligible_repos=[repo2_id])
            other_bare = Path(self.root) / "repos" / f"{repo2_id}.git"
            w2 = Path(self.enterContext(tempfile.TemporaryDirectory()))
            git(w2, "clone", str(other_bare), "w")
            w2r = w2 / "w"
            git(w2r, "config", "user.name", "Owner")
            git(w2r, "config", "user.email", "owner@example.test")
            (w2r / ".github/workflows").mkdir(parents=True)
            (w2r / ".github/workflows/two.yml").write_text(M2_TWO_STEP_WORKFLOW)
            git(w2r, "add", "-A")
            git(w2r, "commit", "-m", "add")
            git(w2r, "push", "origin", "HEAD:refs/heads/main")
            pol2 = self.owner.post(
                f"/api/v1/repos/{repo2_id}/actions/approve",
                json.dumps({"path": ".github/workflows/two.yml", "ref": "main", "version": "0", "request_id": key()}),
                content_type="application/json",
            ).json()
            for _ in range(20):
                d_res = self.owner.post(
                    f"/api/v1/repos/{repo2_id}/actions/{pol2['id']}/dispatch",
                    json.dumps({"ref": "main", "inputs": {}, "request_id": key()}),
                    content_type="application/json",
                )
                self.assertEqual(d_res.status_code, 200, d_res.content)

            run_fresh = self.dispatch(pol["id"], ref=c1, inputs={}).json()
            fresh_claim = self.sup_post(
                tok_a,
                "/api/v1/actions/supervisor/poll",
                {
                    "machine_id": "m-a",
                    "scope_id": "sc-nostarve",
                    "image_digest": IMAGE_DIGEST,
                    "protocol_version": 1,
                    "enforcement": _valid_enforcement(memory_mib=1024),
                },
            ).json()["job"]
            self.assertIsNotNone(fresh_claim)
            self.assertEqual(
                ActionJob.objects.get(pk=fresh_claim["job_pk"]).attempt.run_id, run_fresh["id"]
            )

            from unittest.mock import patch

            # 6. Overall job_deadline_at + cleanup_timeout_seconds enforced on heartbeat & reconcile
            pm_dl = self.sup_post(
                tok_a,
                f"/api/v1/actions/supervisor/claims/{fresh_claim['claim_id']}/permit",
                {"message_id": "pm-dl"},
            ).json()
            self.assertEqual(
                self.sup_post(
                    tok_a,
                    f"/api/v1/actions/supervisor/claims/{fresh_claim['claim_id']}/observe",
                    {
                        "sequence": 1,
                        "message_id": "dl-1",
                        "kind": "launch_ack",
                        "job_digest": fresh_claim["job_digest"],
                        "machine_id": "m-a",
                        "scope_id": "sc-nostarve",
                        "payload": {"permit_id": pm_dl["permit_id"]},
                    },
                ).status_code,
                200,
            )
            dl_claim = JobAttempt.objects.get(claim_id=fresh_claim["claim_id"])
            self.assertIsNotNone(dl_claim.job_deadline_at)
            # Trigger locks job_deadline_at immutably once set
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    JobAttempt.objects.filter(pk=dl_claim.pk).update(
                        job_deadline_at=dl_claim.job_deadline_at - timedelta(seconds=5)
                    )

            # Advance clock past job_deadline_at (within cleanup window) -> timed_out=True, cancel_requested=True
            after_job_dl = dl_claim.job_deadline_at + timedelta(seconds=1)
            with patch("hosting.actions.workers.timezone.now", return_value=after_job_dl):
                hb_to = self.sup_post(
                    tok_a,
                    f"/api/v1/actions/supervisor/claims/{fresh_claim['claim_id']}/heartbeat",
                    {"message_id": "hb-to"},
                )
            self.assertEqual(hb_to.status_code, 200)
            self.assertTrue(hb_to.json()["timed_out"])
            self.assertTrue(hb_to.json()["cancel_requested"])

            # Advance clock past job_deadline_at + cleanup_timeout_seconds -> heartbeat 409 & reconcile fences
            after_hard_stop = dl_claim.job_deadline_at + timedelta(seconds=10)
            with patch("hosting.actions.workers.timezone.now", return_value=after_hard_stop):
                hb_hard = self.sup_post(
                    tok_a,
                    f"/api/v1/actions/supervisor/claims/{fresh_claim['claim_id']}/heartbeat",
                    {"message_id": "hb-hard"},
                )
                self.assertEqual(hb_hard.status_code, 409)
                self.assertEqual(hb_hard.json()["code"], "actions_job_deadline_exceeded")
                rec = actions_workers.reconcile(repo=self.repo_row)
            self.assertEqual(rec["fenced_claims"], 1)
            self.assertEqual(
                JobAttempt.objects.get(claim_id=fresh_claim["claim_id"]).reason,
                "job_deadline_expired",
            )

            # 7. Recovery after policy disablement keeps logs unpublished (reauthorization enforced)
            ActionLogChunk.objects.create(
                job=ActionJob.objects.get(pk=fresh_claim["job_pk"]),
                claim=JobAttempt.objects.get(claim_id=fresh_claim["claim_id"]),
                phase="main",
                step_ordinal=1,
                seq=1,
                line_start=1,
                line_count=1,
                content="should-stay-hidden\n",
                byte_length=19,
                published=False,
            )
            dis = self.owner.post(
                f"{self.actions_url}/{pol['id']}/disable",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
            self.assertEqual(dis.status_code, 200)
            resolved_job = actions_workers.resolve_recovery(
                fresh_claim["job_pk"],
                cleanup_proof=_valid_cleanup_proof("m-a", "sc-nostarve"),
                outcome="failed",
            )
            self.assertIsNone(resolved_job.published_at)
            self.assertFalse(
                ActionLogChunk.objects.filter(job=resolved_job, published=True).exists()
            )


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

        from workers.actions.confinement import measure_rootfs_digest

        self.measured_digest = measure_rootfs_digest()
        enrolled = json.loads(
            self._manage(
                "enroll_actions_pool",
                "linux-e2e",
                "--image-digest",
                self.measured_digest,
                "--labels",
                "ubuntu-latest",
                "--repos",
                str(self.repo_id),
                "--enable",
                "--supervisor",
                "sup-e2e",
                "--machine-id",
                "host-e2e",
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
            image_digest=self.measured_digest,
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
            image_digest=self.measured_digest,
            scratch_root=self.scratch,
            machine_id="host-e2e",
        )
        self.assertTrue(outcome2["claimed"], outcome2)
        self.assertEqual(outcome2["result"]["job_status"], "succeeded", outcome2)
        self.assertEqual(list(self.scratch.iterdir()), [])


class ActionsM2ConfinementSecurityTests(unittest.TestCase):
    """Focused Linux confinement tests: symlinks, RO script mount, scratch cap, rootfs digest, teardown fail-closed."""

    def test_symlink_escape_readonly_script_and_scratch_limit(self):
        from workers.actions.confinement import IsolatedJobWorkspace

        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            ws = IsolatedJobWorkspace(
                tmp,
                "claim-sec-1234567890",
                "scope-sec-1",
                {"vcpus": 1, "memory_mib": 256, "pids_max": 64, "scratch_mib": 1},
            )
            try:
                # 1. Step verifies:
                #    - /workspace is a kernel-enforced tmpfs
                #    - unmeasured host binaries like /usr/bin/python3 are absent from default rootfs
                #    - /gp-script/run.sh is read-only
                #    - symlinked /gp-cmd/env -> /etc/hostname does not leak host data
                #    - /workspace/sub -> /etc symlink cannot be traversed by next step
                rc1, sig1, out1, files1, _canc1 = ws.run_shell_step(
                    ordinal=1,
                    shell="bash",
                    script=(
                        'test "$(stat -f -c %T /workspace)" = "tmpfs"\n'
                        'test ! -e /usr/bin/python3\n'
                        "if echo hacked >> /gp-script/run.sh 2>/dev/null; then exit 99; fi\n"
                        "ln -s /etc /workspace/sub\n"
                        "rm -f /gp-cmd/env && ln -s /etc/hostname /gp-cmd/env\n"
                        "echo 'SAFE=ok' >> /gp-cmd/output\n"
                    ),
                    env={},
                    timeout_seconds=15,
                )
                self.assertEqual(rc1, 0, out1)
                self.assertIsNone(sig1)
                # Symlinked GITHUB_ENV MUST NOT disclose /etc/hostname
                self.assertEqual(files1["GITHUB_ENV"], "")
                self.assertEqual(files1["GITHUB_OUTPUT"].strip(), "SAFE=ok")

                # 2. Next step with working_directory="sub" MUST refuse symlink traversal inside workspace
                rc2, _sig2, out2, _files2, _canc2 = ws.run_shell_step(
                    ordinal=2,
                    shell="bash",
                    script="pwd\n",
                    env={},
                    working_directory="sub",
                    timeout_seconds=15,
                )
                self.assertEqual(rc2, 126)
                self.assertIn("confinement error", out2)

                # 3. Kernel-enforced aggregate 1 MiB tmpfs scratch limit on /workspace fails immediately with ENOSPC
                rc3, sig3, out3, _files3, _canc3 = ws.run_shell_step(
                    ordinal=3,
                    shell="bash",
                    script=(
                        "dd if=/dev/zero of=/workspace/big1 bs=1024 count=650 2>/dev/null\n"
                        "dd if=/dev/zero of=/workspace/big2 bs=1024 count=650\n"
                    ),
                    env={},
                    timeout_seconds=15,
                )
                self.assertNotEqual(rc3, 0, f"expected kernel ENOSPC failure, got rc=0 out={out3}")
                self.assertIn("No space left on device", out3)
            finally:
                proof = ws.teardown()
                self.assertTrue(proof["workspace_removed"])
                self.assertTrue(proof["scope_stopped"])
                self.assertEqual(proof["residual_processes"], 0)

    def test_measured_rootfs_digest_and_mismatch_rejection(self):
        from workers.actions.confinement import ConfinementError, measure_rootfs_digest
        from workers.actions.supervisor import run_once

        with tempfile.TemporaryDirectory() as rootfs:
            f = Path(rootfs) / "marker.txt"
            f.write_text("v1", encoding="utf-8")
            d1 = measure_rootfs_digest(rootfs_dir=rootfs)
            self.assertTrue(d1.startswith("sha256:") and len(d1) == 71)
            f.write_text("v2", encoding="utf-8")
            d2 = measure_rootfs_digest(rootfs_dir=rootfs)
            self.assertNotEqual(d1, d2)

            with tempfile.TemporaryDirectory() as scratch:
                with self.assertRaises(ConfinementError):
                    run_once(
                        base_url="http://127.0.0.1:9",
                        token="dummy-token-value-12345678901234567890",
                        scratch_root=scratch,
                        image_digest="sha256:" + ("0" * 64),
                        rootfs_dir=rootfs,
                    )

    def test_teardown_fails_closed_on_incomplete_properties_errors_and_timeout(self):
        from unittest.mock import patch

        from workers.actions.confinement import IsolatedJobWorkspace

        bad_responses = (
            ("empty_ok", subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr="")),
            ("error_rc", subprocess.CompletedProcess(["systemctl"], 1, stdout="", stderr="bus error")),
            (
                "missing_control_group",
                subprocess.CompletedProcess(
                    ["systemctl"], 0, stdout="LoadState=loaded\nActiveState=inactive\n", stderr=""
                ),
            ),
            (
                "empty_load_state",
                subprocess.CompletedProcess(
                    ["systemctl"],
                    0,
                    stdout="LoadState=\nActiveState=inactive\nSubState=dead\nControlGroup=\n",
                    stderr="",
                ),
            ),
            (
                "bad_control_group",
                subprocess.CompletedProcess(
                    ["systemctl"],
                    0,
                    stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nControlGroup=relative/path\n",
                    stderr="",
                ),
            ),
            (
                "inconsistent_inactive_failed",
                subprocess.CompletedProcess(
                    ["systemctl"],
                    0,
                    stdout="LoadState=loaded\nActiveState=inactive\nSubState=failed\nControlGroup=\n",
                    stderr="",
                ),
            ),
            (
                "inconsistent_failed_dead",
                subprocess.CompletedProcess(
                    ["systemctl"],
                    0,
                    stdout="LoadState=loaded\nActiveState=failed\nSubState=dead\nControlGroup=\n",
                    stderr="",
                ),
            ),
        )
        for label, resp in bad_responses:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                os.chmod(tmp, 0o700)
                ws = IsolatedJobWorkspace(tmp, f"claim-fc-{label[:8]}", f"scope-{label}", {})
                ws._units_launched.append(f"gp-act-{label}.scope")
                with patch("workers.actions.confinement.subprocess.run", return_value=resp):
                    proof = ws.teardown()
                self.assertFalse(proof["scope_stopped"], proof)
                self.assertEqual(proof["residual_processes"], -1, proof)

        # Failed `systemctl revert` on the per-job slice MUST fail closed even if `show` says inactive/dead
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            ws_rev = IsolatedJobWorkspace(tmp, "claim-revfail-1234", "scope-rev-1", {})
            ws_rev._job_slice = "gpact-claimrevfail1234.slice"

            def _mock_revert_fail(cmd, **_kwargs):
                if "revert" in cmd:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="revert failed")
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="LoadState=loaded\nActiveState=inactive\nSubState=dead\nControlGroup=\n",
                    stderr="",
                )

            with patch("workers.actions.confinement.subprocess.run", side_effect=_mock_revert_fail):
                proof_rev = ws_rev.teardown()
            self.assertFalse(proof_rev["scope_stopped"], proof_rev)
            self.assertEqual(proof_rev["residual_processes"], -1, proof_rev)

        # Blocking cleanup deletion subprocess MUST be killed & reaped at deadline (zero continuing work)
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            ws_slow = IsolatedJobWorkspace(tmp, "claim-slow-rm-1234", "scope-slow-1", {})
            launched = []

            def _spawn_blocking(_path):
                p = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    start_new_session=True,
                )
                launched.append(p)
                return p

            with patch.object(ws_slow, "_spawn_remove_tree", side_effect=_spawn_blocking):
                proof_slow = ws_slow.teardown(timeout_seconds=0.1)
            self.assertEqual(len(launched), 1)
            self.assertIsNotNone(launched[0].poll(), "cleanup subprocess was NOT killed before return")
            self.assertTrue(proof_slow["cleanup_timed_out"], proof_slow)
            self.assertFalse(proof_slow["workspace_removed"], proof_slow)
            self.assertFalse(proof_slow["scope_stopped"], proof_slow)
            self.assertEqual(proof_slow["residual_processes"], -1, proof_slow)

    def test_persistent_workspace_memory_bounded_by_shared_job_slice(self):
        from workers.actions.confinement import IsolatedJobWorkspace

        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            ws = IsolatedJobWorkspace(
                tmp,
                "claim-memcap-1234567",
                "scope-memcap-1",
                {"vcpus": 1, "memory_mib": 64, "pids_max": 64, "scratch_mib": 128},
            )
            try:
                rc1, sig1, out1, _f1, _c1 = ws.run_shell_step(
                    ordinal=1,
                    shell="bash",
                    script="dd if=/dev/urandom of=/workspace/f1 bs=1M count=40 2>/dev/null\n",
                    env={},
                    timeout_seconds=20,
                )
                self.assertEqual(rc1, 0, out1)
                self.assertIsNone(sig1)

                # Second 40 MiB write pushes combined job slice past 64 MiB -> MUST fail/OOM
                rc2, sig2, out2, _f2, _c2 = ws.run_shell_step(
                    ordinal=2,
                    shell="bash",
                    script="dd if=/dev/urandom of=/workspace/f2 bs=1M count=40 2>/dev/null\n",
                    env={},
                    timeout_seconds=20,
                )
                self.assertTrue(
                    rc2 != 0 or sig2 is not None,
                    f"expected shared 64 MiB job slice cap to reject 80 MiB tmpfs, got rc={rc2} sig={sig2} out={out2}",
                )
            finally:
                proof = ws.teardown()
                self.assertTrue(proof["workspace_removed"], proof)
                self.assertTrue(proof["scope_stopped"], proof)
                self.assertEqual(proof["residual_processes"], 0, proof)
