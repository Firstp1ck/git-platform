"""M7f1 (item 39): deployment requests to an environment's receiver, sending and holding."""

import fcntl
import hmac
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from hosting import destinations, receiver
from hosting.actions import deployment_requests
from hosting.actions.variables import next_revision
from hosting.models import (
    ActionDeployment,
    ActionDeploymentAttempt,
    ActionDeploymentRequest,
    ActionEnvironment,
    ActionEnvironmentGate,
    ActionEnvironmentSnapshot,
    ActionJob,
    Grant,
    RunArtifact,
)

from . import test_delivery as delivery_tests
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers
from .test_actions_m7_deployments import NO_DEPLOYMENT, Job
from .test_actions_m7_environments import EnvironmentRunCase, add_user
from .test_extensions import MANIFEST
from .test_reviews import key

ACCEPTED = b"HTTP/1.1 202 Accepted\r\n\r\n"


class ReceiverCase(ArtifactRpcHelpers, EnvironmentRunCase):
    """Runs of the `deploy` workflow with operator destinations and no network."""

    def setUp(self):
        super().setUp()
        self.config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "targets.json"
        self.config.touch(mode=0o600)
        self.target = dict(
            name="builds",
            generation=2,
            host="builds.example.org",
            port=443,
            address="1.1.1.1",
            path="/deployments",
            key=secrets.token_hex(32),
        )
        self.audit = dict(self.target, name="audit", key=secrets.token_hex(32))
        self.configure(self.target, self.audit)
        self.enterContext(
            patch.dict(os.environ, GIT_PLATFORM_DESTINATIONS=str(self.config), GIT_PLATFORM_DELIVERY="1")
        )
        self.enterContext(
            patch.object(socket.socket, "connect", side_effect=AssertionError("Unexpected network access"))
        )

    def configure(self, *rows):
        self.config.write_text(json.dumps(dict(destinations=rows)))

    def post_environment(self, name="production", version=0, client=None, **fields):
        body = {"reviewers": "", "wait_timer": "0", "branch_policy": "all", "patterns": "", **fields}
        return (client or self.owner).post(
            f"{self.actions_url}/environments/{name}",
            json.dumps({"request_id": key(), "version": str(version), **body}),
            content_type="application/json",
        )

    def env(self, name="production"):
        return ActionEnvironment.objects.get(repo=self.repo_row, key=name.lower())

    def claim(self):
        job = Job(self, next(self.scopes))
        self.assertEqual(job.job.job_id, "deploy")
        return job

    def finish(self, job, exit_code=0):
        with self.captureOnCommitCallbacks(execute=True):
            job.finish(exit_code)

    def deploy(self, *, artifact=False):
        """One run whose `deploy` job succeeds; its `after` job runs too, so the run ends."""
        attempt = self.start()
        job = self.claim()
        if artifact:
            self.upload(job, "dist")
        self.finish(job)
        self.run_job("after")
        return ActionDeployment.objects.get(job=self.job(attempt))

    def request_of(self, deployment):
        return ActionDeploymentRequest.objects.get(deployment=deployment)

    def send(self, *replies, query=None, **options):
        """Run the operator command with receiver.send answering `replies` in order, or calling
        a single callable reply for every send. Ledger queries answer `query` (by default none
        arrives, so an unresolved request stays unresolved)."""
        answers = replies[0] if len(replies) == 1 and callable(replies[0]) else list(replies)
        query = TimeoutError("private") if query is None else query
        with (
            patch.object(receiver, "send", side_effect=answers) as send,
            patch.object(receiver, "query", side_effect=query) as self.queried,
        ):
            output = self.operate("deliver_deployments", **options)
        return send, output

    def refused(self, guard, operation):
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            operation()
        self.assertIn(guard, str(caught.exception))


class ReceiverConfigurationTests(ReceiverCase):
    def test_an_extension_limited_to_release_events_cannot_receive_deployments(self):
        self.configure(dict(self.target, manifest=MANIFEST))
        self.assertEqual(destinations.configuration()[0], "ready")
        self.error(self.post_environment(receiver="builds"), 400, "invalid_input")

    def test_older_clients_keep_their_receipts_and_the_receiver(self):
        request_id = key()
        body = {"request_id": request_id, "version": "0", "reviewers": "", "wait_timer": "0",
                "branch_policy": "all", "patterns": ""}
        url = f"{self.actions_url}/environments/production"
        first = self.owner.post(url, json.dumps(body), content_type="application/json")
        self.assertEqual(first.status_code, 200, first.content)
        replay = self.owner.post(url, json.dumps(body), content_type="application/json")
        self.assertEqual(replay.json(), first.json())
        self.error(
            self.owner.post(url, json.dumps({**body, "receiver": "builds"}), content_type="application/json"),
            409,
            "request_id_conflict",
        )
        self.assertIsNone(self.owner.get(url).json()["receiver"])

        version = self.post_environment(version=first.json()["version"], receiver="builds").json()["version"]
        env = self.env()
        builds = destinations.configuration()[1]["builds"]
        self.assertEqual(
            (env.receiver, env.receiver_generation, env.receiver_revision), ("builds", 2, builds.revision)
        )
        self.assertEqual(self.member.get(url).json()["receiver"], "builds")
        # Omitting the field keeps the receiver; an empty value removes it.
        version = self.post_environment(version=version, wait_timer="1").json()["version"]
        self.assertEqual(self.env().receiver, "builds")
        self.assertEqual(self.post_environment(version=version, receiver="").status_code, 200)
        self.assertEqual(
            (self.env().receiver, self.env().receiver_generation, self.env().receiver_revision), (None, None, None)
        )

    def test_only_a_configured_destination_is_accepted(self):
        self.error(self.post_environment(receiver="missing"), 400, "invalid_input")
        self.error(self.post_environment(receiver="Builds"), 400, "invalid_input")
        self.assertEqual(self.post_environment(client=self.member, receiver="builds").status_code, 403)
        with patch.dict(os.environ, GIT_PLATFORM_DESTINATIONS=str(self.config.with_name("absent.json"))):
            self.error(self.post_environment(receiver="builds"), 409, "actions_receiver_unavailable")
        self.assertFalse(ActionEnvironment.objects.exists())

    def test_sql_keeps_receiver_fields_complete_and_snapshots_exact(self):
        version = self.post_environment(receiver="builds").json()["version"]
        env = self.env()
        self.refused(
            "action_environment_receiver_update",
            lambda: ActionEnvironment.objects.filter(pk=env.pk).update(
                version=next_revision(self.repo_row), receiver_generation=None
            ),
        )
        self.refused(
            "action_environment_receiver_update",
            lambda: ActionEnvironment.objects.filter(pk=env.pk).update(
                version=next_revision(self.repo_row), receiver="Not-A-Name"
            ),
        )
        self.refused(
            "action_environment_receiver_update",
            lambda: ActionEnvironment.objects.filter(pk=env.pk).update(
                version=next_revision(self.repo_row), receiver_revision="x" * 64
            ),
        )
        snapshot = dict(repo=self.repo_row, environment_pk=env.pk, revision=version, variables={},
                        created_at=timezone.now())
        self.refused(
            "action_environment_snapshot_insert",
            lambda: ActionEnvironmentSnapshot.objects.create(**snapshot),
        )
        self.refused(
            "action_environment_snapshot_insert",
            lambda: ActionEnvironmentSnapshot.objects.create(
                **snapshot, receiver="audit", receiver_generation=2, receiver_revision=env.receiver_revision
            ),
        )
        ActionEnvironmentSnapshot.objects.create(
            **snapshot,
            receiver="builds",
            receiver_generation=env.receiver_generation,
            receiver_revision=env.receiver_revision,
        )


class DeploymentRequestTests(ReceiverCase):
    def test_success_records_one_request_with_fixed_provenance(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        job = self.claim()
        self.upload(job, "dist")
        # An upload the job never finished is not part of the request.
        self.ok(job.runtime_token, "CreateArtifact", {**job.ids, "name": "partial", "version": 4})
        self.finish(job)
        deployment = ActionDeployment.objects.get(job=self.job(attempt))
        row = self.request_of(deployment)
        artifact = RunArtifact.objects.get(reservation__job=job.job)
        builds = destinations.configuration()[1]["builds"]
        self.assertEqual(
            (row.state, row.attempt_count, row.destination, row.destination_generation, row.destination_revision,
             row.environment_key),
            ("pending", 0, "builds", 2, builds.revision, "production"),
        )
        self.assertEqual(
            json.loads(row.body),
            {
                "event": "deployment.requested",
                "deployment_id": deployment.pk,
                "repository": {"id": self.repo_row.pk, "name": "lab/relay"},
                "environment": "production",
                "commit": self.commit,
                "ref": deployment.ref,
                "run_id": attempt.run_id,
                "attempt": 1,
                "job": "deploy",
                "artifacts": [{"name": "dist", "digest": artifact.sha256, "size": len(ZIP)}],
            },
        )
        self.assertEqual(self.job(attempt).status, "succeeded")

    def test_no_receiver_cancellation_and_failure_record_nothing(self):
        version = self.post_environment().json()["version"]
        self.deploy()
        self.assertFalse(ActionDeploymentRequest.objects.exists())
        self.post_environment(version=version, receiver="builds", reviewers="lab")
        cancelled = self.start()
        resp = self.owner.post(
            f"{self.actions_url}/runs/{cancelled.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        failed = self.start()
        self.assertEqual(self.decide(failed, self.owner).status_code, 200)
        self.finish(self.claim(), exit_code=1)
        self.assertEqual(self.job(failed).status, "failed")
        self.assertFalse(ActionDeploymentRequest.objects.exists())
        # Nothing holds the environment.
        third = self.start()
        self.assertEqual(self.decide(third, self.owner).status_code, 200)
        self.claim()

    def test_a_pending_request_holds_later_jobs_by_name_across_recreation(self):
        version = self.post_environment(receiver="builds").json()["version"]
        row = self.request_of(self.deploy())
        self.assertEqual(row.state, "pending")
        attempt = self.start()
        self.nothing_claimable()
        self.assertEqual(self.job(attempt).status, "waiting")

        # Deleting the environment fails the waiting job; a recreated one with another case is
        # still held by the earlier request.
        resp = self.owner.post(
            f"{self.actions_url}/environments/production/delete",
            json.dumps({"request_id": key(), "version": str(version)}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.post_environment(name="Production").status_code, 200)
        later = self.start()
        self.assertEqual(ActionEnvironmentGate.objects.get(job=self.job(later)).environment_name, "Production")
        self.nothing_claimable()

        # The recreated environment names no receiver, so the request stops unsent and releases.
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason, row.attempt_count), ("stopped", "environment_changed", 0))
        self.assertIsNotNone(row.resolved_at)
        self.claim()

    def test_accepted_once_and_never_sent_again(self):
        self.post_environment(receiver="builds")
        deployment = self.deploy(artifact=True)
        row = self.request_of(deployment)
        seen = []

        def accept(target, outgoing):
            self.assertTrue(all(block._from_testcase for block in connection.atomic_blocks))
            self.assertEqual(
                ActionDeploymentAttempt.objects.get(request=row).outcome, "sending"
            )
            seen.append((target.name, outgoing.delivery, outgoing.body))
            return 202

        send, output = self.send(accept)
        self.assertIn("deployment requests sent: 1", output)
        self.assertEqual(seen, [("builds", deployment.pk, row.body)])
        row.refresh_from_db()
        attempt = row.attempts.get()
        self.assertEqual((row.state, row.attempt_count, attempt.outcome, attempt.http_status), ("accepted", 1, "accepted", 202))
        self.assertEqual(row.resolved_at, attempt.finished_at)
        send, _ = self.send()
        send.assert_not_called()
        self.start()
        self.claim()

    def test_time_behind_a_receiver_is_not_a_runner_capacity_wait(self):
        self.post_environment(receiver="builds")
        self.deploy()
        waiting = self.start()
        self.nothing_claimable()
        later = timezone.now() + timedelta(minutes=35)
        with patch.object(timezone, "now", return_value=later):
            self.send(202)
            self.assertEqual(self.claim().job.pk, self.job(waiting).pk)

    def test_a_rejection_releases_the_environment(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        send, _ = self.send(404)
        self.assertEqual(send.call_count, 1)
        row.refresh_from_db()
        attempt = row.attempts.get()
        self.assertEqual((row.state, attempt.outcome, attempt.http_status), ("rejected", "rejected", 404))
        self.assertEqual(row.resolved_at, attempt.finished_at)
        self.start()
        self.claim()

    def test_an_ambiguous_answer_holds_without_a_resend(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        send, _ = self.send(TimeoutError("private"))
        self.assertEqual(send.call_count, 1)
        row.refresh_from_db()
        attempt = row.attempts.get()
        self.assertEqual((row.state, attempt.outcome, attempt.http_status, row.resolved_at), ("unresolved", "timeout", None, None))
        send, _ = self.send()
        send.assert_not_called()
        self.assertEqual(row.attempts.count(), 1)
        self.start()
        self.nothing_claimable()

    def test_every_ambiguous_answer_stays_unresolved(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        outside = patch.object(deployment_requests, "connection", SimpleNamespace(atomic_blocks=[]))
        for reply, outcome, status in (
            (408, "uncertain", 408),
            (429, "uncertain", 429),
            (302, "uncertain", 302),
            (500, "uncertain", 500),
            (599, "uncertain", 599),
            (TimeoutError("private"), "timeout", None),
            (ConnectionResetError("private"), "transport", None),
            (OSError("private"), "transport", None),
        ):
            with self.subTest(reply=reply), transaction.atomic():
                admitted = deployment_requests.admit(self.repo_row.pk, set(), time.monotonic() + 60)
                self.assertEqual(admitted[0].pk, row.pk)
                with patch.object(receiver, "send", side_effect=[reply]), outside:
                    self.assertEqual(deployment_requests.transmit(admitted[2], admitted[0]), (outcome, status))
                deployment_requests.finish(admitted[0], admitted[1], outcome, status)
                row.refresh_from_db()
                self.assertEqual((row.state, row.resolved_at), ("unresolved", None))
                transaction.set_rollback(True)
        for status, outcome in ((200, "accepted"), (299, "accepted"), (400, "rejected"), (499, "rejected")):
            self.assertEqual(deployment_requests.outcome_of(status), outcome)

    def test_an_interrupted_sender_leaves_the_request_unresolved(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        with self.assertRaises(KeyboardInterrupt):
            self.send(KeyboardInterrupt())
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().outcome), ("sending", "sending"))
        self.start()
        self.nothing_claimable()
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().outcome, row.attempt_count), ("unresolved", "interrupted", 1))
        self.nothing_claimable()

    def test_process_exit_during_send_keeps_the_attempt_across_restart(self):
        # A TestCase transaction alone cannot prove that another process sees the attempt.
        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self.settings(SECRET_KEY=secrets.token_urlsafe(64)):
            (data / "secret_key").write_text(settings.SECRET_KEY)
            self.post_environment(receiver="builds")
            self.deploy()
        database = data / "platform.sqlite3"
        database.touch(mode=0o600)
        with closing(sqlite3.connect(database)) as db:
            db.executescript("\n".join(connection.connection.iterdump()))

        def run_sender(expected):
            script = """
import os, socket
from unittest.mock import patch
from django.core.management import call_command
from django.db import connection
from hosting import receiver

def interrupt(*args):
    assert not connection.in_atomic_block
    os._exit(76)

with (
    patch.object(socket.socket, "connect", side_effect=AssertionError),
    patch.object(receiver, "send", interrupt),
    patch.object(receiver, "query", side_effect=TimeoutError),
):
    call_command("deliver_deployments", os.environ["TEST_REPOSITORY"])
"""
            result = subprocess.run(
                [sys.executable, "-B", "manage.py", "shell", "-c", script],
                env=dict(os.environ, GIT_PLATFORM_DATA=str(data), TEST_REPOSITORY=str(self.repo_row.pk)),
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=20,
            )
            self.assertEqual(result.returncode, expected, result.stderr[-512:])
            with closing(sqlite3.connect(database)) as db:
                return db.execute(
                    "SELECT r.state, r.attempt_count, a.outcome FROM hosting_actiondeploymentrequest r "
                    "JOIN hosting_actiondeploymentattempt a ON a.request_id=r.id"
                ).fetchall()

        self.assertEqual(run_sender(76), [("sending", 1, "sending")])
        self.assertEqual(run_sender(0), [("unresolved", 1, "interrupted")])

    def test_a_concurrent_sender_is_refused(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        path = settings.DATA / f".deployments-{self.repo_row.pk}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(receiver, "send") as send, self.assertRaisesRegex(CommandError, "busy"):
                self.operate("deliver_deployments")
            send.assert_not_called()
        finally:
            os.close(fd)
        # Without the lock, the database still admits one attempt per request.
        ActionDeploymentAttempt.objects.create(request=row, number=1, started_at=timezone.now())
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=2, started_at=timezone.now()),
        )
        self.refused(
            "action_deployment_request_update",
            lambda: ActionDeploymentRequest.objects.filter(pk=row.pk).update(state="pending", attempt_count=0),
        )

    def test_delivery_stays_behind_the_worker_flag_and_configuration(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        with patch.dict(os.environ, GIT_PLATFORM_DELIVERY=""), self.assertRaisesRegex(CommandError, "disabled"):
            self.send()
        self.config.write_text("{")
        with self.assertRaisesRegex(CommandError, "paused"):
            self.send()
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count), ("pending", 0))

    def test_a_changed_destination_stops_the_request_unsent(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        self.configure(dict(self.target, generation=3), self.audit)
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "receiver_changed"))

    def test_revoked_authority_stops_the_request_unsent(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        User.objects.filter(username="lab").update(is_active=False)
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "authority_revoked"))

    def test_new_rules_stop_the_request_even_with_the_same_destination(self):
        version = self.post_environment(receiver="builds").json()["version"]
        row = self.request_of(self.deploy())
        self.assertEqual(self.post_environment(version=version, reviewers="lab").status_code, 200)
        send, _ = self.send(202)
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "environment_changed"))

    def test_refused_delivery_does_not_rewrite_a_waiting_attempt(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        self.finish(self.claim())
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "waiting")
        User.objects.filter(username="lab").update(is_active=False)
        send, _ = self.send(202)
        send.assert_not_called()
        self.assertEqual(ActionDeploymentRequest.objects.get().reason, "authority_revoked")
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "waiting")

    def test_departed_reviewer_cannot_authorize_a_later_send(self):
        reviewer = add_user("sam", "reader")
        self.post_environment(receiver="builds", reviewers="sam")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, reviewer).status_code, 200)
        self.finish(self.claim())
        Grant.objects.filter(user__username="sam").delete()
        send, _ = self.send(202)
        send.assert_not_called()
        row = ActionDeploymentRequest.objects.get()
        self.assertEqual((row.state, row.reason), ("stopped", "environment_changed"))

    def test_cancellation_stops_delivery_while_the_next_job_is_still_running(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        self.finish(self.claim())
        after = Job(self, next(self.scopes))
        self.assertEqual(after.job.job_id, "after")
        resp = self.owner.post(
            f"{self.actions_url}/runs/{attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertIsNotNone(attempt.graph.cancel_requested_at)
        send, _ = self.send(202)
        send.assert_not_called()
        row = ActionDeploymentRequest.objects.get()
        self.assertEqual((row.state, row.reason), ("stopped", "run_stopped"))

    def test_an_expired_artifact_stops_delivery_before_it_is_purged(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        expiry = RunArtifact.objects.get(reservation__job=row.deployment.job).expires_at
        with patch.object(timezone, "now", return_value=expiry):
            send, _ = self.send(202)
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "artifact_unavailable"))

    def test_a_cancelled_run_stops_its_unsent_request(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        self.finish(self.claim())
        resp = self.owner.post(
            f"{self.actions_url}/runs/{attempt.run_id}/cancel",
            json.dumps({"request_id": key()}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        attempt.refresh_from_db()
        self.assertEqual(attempt.status, "cancelled")
        send, _ = self.send()
        send.assert_not_called()
        row = self.request_of(ActionDeployment.objects.get(job=self.job(attempt)))
        self.assertEqual((row.state, row.reason), ("stopped", "run_stopped"))

    def test_a_purged_artifact_stops_the_request_unsent(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        RunArtifact.objects.filter(reservation__job=row.deployment.job).update(purged=True)
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "artifact_unavailable"))

    def test_a_change_during_the_job_does_not_redirect_it(self):
        version = self.post_environment(receiver="builds").json()["version"]
        attempt = self.start()
        job = self.claim()
        self.post_environment(version=version, receiver="audit")
        self.finish(job)
        row = self.request_of(ActionDeployment.objects.get(job=self.job(attempt)))
        self.assertEqual(row.destination, "builds")
        send, _ = self.send()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason), ("stopped", "environment_changed"))

    def test_an_overlapping_job_neither_launches_past_nor_overtakes_an_earlier_request(self):
        self.post_environment(receiver="builds")
        first_attempt = self.start()
        first = self.claim()
        second_attempt = self.start()
        second = self.claim()
        third_attempt = self.start()
        claimed = self.poll(self.token, scope := next(self.scopes))
        self.assertEqual(claimed["plan"]["job_id"], "deploy")
        self.finish(first)
        self.finish(second)
        first_row = self.request_of(ActionDeployment.objects.get(job=self.job(first_attempt)))
        second_row = self.request_of(ActionDeployment.objects.get(job=self.job(second_attempt)))
        self.assertLess(first_row.pk, second_row.pk)

        # The third job was claimed before any request existed; its launch is refused.
        with self.captureOnCommitCallbacks(execute=True):
            permit = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{claimed['claim_id']}/permit",
                {"message_id": f"{claimed['claim_id']}-p"},
            )
        self.error(permit, 409, "actions_permit_denied")
        third = self.job(third_attempt)
        self.assertEqual((third.status, third.reason), ("failed", "environment_receiver_unresolved"))
        self.assertEqual(ActionEnvironmentGate.objects.get(job=third).status, "approved")
        del scope

        send, _ = self.send(503)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[1].delivery, first_row.deployment_id)
        first_row.refresh_from_db()
        second_row.refresh_from_db()
        self.assertEqual((first_row.state, second_row.state), ("unresolved", "pending"))
        send, _ = self.send()
        send.assert_not_called()

    def test_a_signed_request_reaches_a_disposable_receiver_once(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        pool, receive, client, names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        future = pool.submit(receive, ACCEPTED)
        now = int(time.time())
        with patch.object(receiver.time, "time", return_value=now):
            output = self.operate("deliver_deployments")
        self.assertIn("sent: 1", output)
        start, headers, body = future.result(timeout=4)
        self.assertEqual(start, "POST /deployments HTTP/1.1")
        self.assertEqual(names, ["builds.example.org"])
        self.assertEqual(headers["X-GP-Delivery"], str(row.deployment_id))
        signed = f"{now}.{row.deployment_id}.".encode() + body
        signature = hmac.new(bytes.fromhex(self.target["key"]), signed, "sha256").hexdigest()
        self.assertTrue(hmac.compare_digest(headers["X-GP-Signature"], "sha256=" + signature))
        self.assertEqual(body, row.body.encode())
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempts.get().http_status), ("accepted", 202))
        self.operate("deliver_deployments")
        self.assertEqual(row.attempts.count(), 1)

    disposable_receiver = delivery_tests.DeliveryTests.disposable_receiver

    def test_sending_inside_a_transaction_is_refused(self):
        with transaction.atomic(), patch.object(receiver, "send") as send, self.assertRaises(RuntimeError):
            deployment_requests.transmit(None, None)
        send.assert_not_called()


class DeploymentRequestGuardTests(ReceiverCase):
    """The ledger's SQL guards, at the real database boundary."""

    def cleaning(self, *, second_artifact=False):
        self.post_environment(receiver="builds")
        attempt = self.start()
        job = self.claim()
        self.upload(job, "dist")
        if second_artifact:
            self.upload(job, "docs")
        for step in job.claimed["plan"]["steps"]:
            job.observe("step_start", {"ordinal": step["ordinal"], "phase": "main"})
            job.observe("step_end", {"ordinal": step["ordinal"], "phase": "main", "exit_code": 0})
        job.observe("cleanup_proof", {"workspace_removed": True, "scope_stopped": True, "residual_processes": 0})
        deploy = self.job(attempt)
        self.assertEqual(deploy.status, "cleaning")
        return job, deploy

    def test_duplicate_artifact_cannot_replace_another_in_the_request(self):
        _, deploy = self.cleaning(second_artifact=True)
        with transaction.atomic():
            row = deployment_requests.intend(deploy, timezone.now())
            transaction.set_rollback(True)
        body = json.loads(row.body)
        self.assertEqual([a["name"] for a in body["artifacts"]], ["dist", "docs"])
        body["artifacts"][1] = body["artifacts"][0]
        row.body = json.dumps(body)
        self.refused("action_deployment_request_insert", lambda: row.save(force_insert=True))

    def test_a_request_cannot_be_sent_before_the_job_succeeds(self):
        _, deploy = self.cleaning()
        row = deployment_requests.intend(deploy, timezone.now())
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=1, started_at=timezone.now()),
        )

    def test_a_request_copies_its_deployment_job_snapshot_and_artifacts(self):
        job, deploy = self.cleaning()
        with transaction.atomic():
            good = deployment_requests.intend(deploy, timezone.now())
            fields = {f.attname: getattr(good, f.attname) for f in good._meta.concrete_fields if f.attname != "id"}
            transaction.set_rollback(True)
        body = json.loads(fields["body"])

        def with_body(**changes):
            return {**fields, "body": json.dumps({**body, **changes})}

        artifact = body["artifacts"][0]
        for name, values in (
            ("commit", with_body(commit="b" * 40)),
            ("ref", with_body(ref="refs/heads/other")),
            ("extra key", with_body(extra=1)),
            ("event", with_body(event="deployment.created")),
            ("run", with_body(run_id=body["run_id"] + 1)),
            ("run as text", with_body(run_id=str(body["run_id"]))),
            ("job", with_body(job="after")),
            ("repository", with_body(repository={"id": body["repository"]["id"], "name": "lab/other"})),
            ("digest", with_body(artifacts=[{**artifact, "digest": "0" * 64}])),
            ("encoded object", with_body(artifacts=[json.dumps(artifact)])),
            ("size", with_body(artifacts=[{**artifact, "size": str(artifact["size"])}])),
            ("no artifacts", with_body(artifacts=[])),
            ("twice", with_body(artifacts=[artifact, artifact])),
            ("destination", {**fields, "destination": "audit"}),
            ("generation", {**fields, "destination_generation": 3}),
            ("revision", {**fields, "destination_revision": "0" * 64}),
            ("key", {**fields, "environment_key": "staging"}),
            ("state", {**fields, "state": "accepted"}),
            ("attempts", {**fields, "attempt_count": 1}),
        ):
            with self.subTest(name):
                self.refused(
                    "action_deployment_request_insert", lambda v=values: ActionDeploymentRequest.objects.create(**v)
                )

        # A success without its request, or another ending beside one, never commits.
        self.refused(
            "action_job_deployment_request",
            lambda: ActionJob.objects.filter(pk=deploy.pk).update(status="succeeded"),
        )
        with transaction.atomic():
            ActionDeploymentRequest.objects.create(**fields)
            self.refused(
                "action_job_deployment_request",
                lambda: ActionJob.objects.filter(pk=deploy.pk).update(status="failed"),
            )
            transaction.set_rollback(True)

        self.finish_job(job)
        row = ActionDeploymentRequest.objects.get()
        self.assertEqual(row.body, fields["body"])
        # Once the job ended, no second request can be written for it.
        self.refused("action_deployment_request_insert", lambda: ActionDeploymentRequest.objects.create(**fields))

    def finish_job(self, job):
        with self.captureOnCommitCallbacks(execute=True):
            job.observe("complete", {})

    def test_a_missed_completion_path_fails_instead_of_losing_the_request(self):
        job, deploy = self.cleaning()
        with patch.object(deployment_requests, "intend", return_value=None):
            try:
                self.finish_job(job)
                failed = False
            except (IntegrityError, AssertionError):
                failed = True
        self.assertTrue(failed)
        deploy.refresh_from_db()
        self.assertEqual(deploy.status, "cleaning")
        self.assertFalse(ActionDeploymentRequest.objects.exists())

    def test_only_attempts_move_a_request(self):
        job, _deploy = self.cleaning()
        self.finish_job(job)
        row = ActionDeploymentRequest.objects.get()
        for changes in (
            {"state": "accepted"},
            {"state": "sending", "attempt_count": 1},
            {"state": "stopped", "reason": "Bad Reason", "resolved_at": timezone.now()},
            {"body": "{}"},
            {"destination": "audit"},
        ):
            with self.subTest(changes=changes):
                self.refused(
                    "action_deployment_request_update",
                    lambda c=changes: ActionDeploymentRequest.objects.filter(pk=row.pk).update(**c),
                )
        self.refused("action_deployment_request_keep", lambda: ActionDeploymentRequest.objects.filter(pk=row.pk).delete())
        now = timezone.now()
        self.refused(
            "action_deployment_attempt_insert",
            lambda: ActionDeploymentAttempt.objects.create(request=row, number=1, started_at=now, outcome="accepted"),
        )
        attempt = ActionDeploymentAttempt.objects.create(request=row, number=1, started_at=now)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count), ("sending", 1))
        for outcome, status in (
            ("accepted", 500),
            ("rejected", 429),
            ("rejected", 408),
            ("uncertain", 404),
            ("uncertain", 204),
            ("timeout", 504),
            ("accepted", None),
        ):
            with self.subTest(outcome=outcome, status=status):
                self.refused(
                    "action_deployment_attempt_update",
                    lambda o=outcome, s=status: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(
                        outcome=o, http_status=s, finished_at=timezone.now()
                    ),
                )
        self.refused(
            "action_deployment_request_update",
            lambda: ActionDeploymentRequest.objects.filter(pk=row.pk).update(
                state="stopped", reason="manual", resolved_at=timezone.now()
            ),
        )
        ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(
            outcome="uncertain", http_status=503, finished_at=timezone.now()
        )
        row.refresh_from_db()
        self.assertEqual((row.state, row.resolved_at), ("unresolved", None))
        self.refused(
            "action_deployment_attempt_update",
            lambda: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).update(outcome="accepted", http_status=200),
        )
        self.refused("action_deployment_attempt_keep", lambda: ActionDeploymentAttempt.objects.filter(pk=attempt.pk).delete())


class NoDeploymentRecordTests(ReceiverCase):
    workflow = NO_DEPLOYMENT

    def test_deployment_false_records_no_request(self):
        self.post_environment(receiver="builds")
        attempt = self.start()
        self.finish(self.claim())
        self.assertFalse(ActionDeployment.objects.filter(job=self.job(attempt)).exists())
        self.assertFalse(ActionDeploymentRequest.objects.exists())
        self.run_job("after")
        self.start()
        self.claim()
