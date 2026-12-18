"""M4 item 26: job grants across role loss, expiry, renewal and artifact transfers that span expiry.

Every test freezes `django.utils.timezone.now` once its job runs and then moves it explicitly, so
no test sleeps and each lifetime ends only when the clock is moved past it. While the clock moves,
the supervisor heartbeats at most every 25 seconds, which keeps the 30-second claim lease from
ending except in the test about the lease. The lifetimes these tests separate:

- the transfer grant: five minutes, renewable up to 60 seconds after it expires;
- the runtime and API grants: the job timeout, at most two hours;
- the claim lease: 30 seconds after the latest heartbeat or observation;
- the job deadline: the job timeout after launch, or the run timeout after the run started;
- a signed download URL: ten minutes.

Assertions compare status codes, error codes and byte digests, so a failure never prints a token,
a signed URL or fixture bytes.
"""

import hashlib
import io
import itertools
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store, membership
from hosting.actions import bundles
from hosting.actions import workers as actions_workers
from hosting.models import (
    ActionAttempt,
    ActionGrant,
    ActionRun,
    ArtifactReservation,
    JobAttempt,
    RunArtifact,
)

from . import test_actions_m5 as m5
from .test_actions_m2 import IMAGE_DIGEST
from .test_actions_m4 import _make_pre_main_post_bundle
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers, Running, block_id, block_list
from .test_actions_m6_artifacts import archive
from .test_landing import LandingCase

BUILD_PATH = ".github/workflows/build.yml"
BUILD = """name: Build
on:
  workflow_dispatch:
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - run: echo build
  after:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo after
"""

READER_PATH = ".github/workflows/reader.yml"
READER = """name: Reader
on:
  workflow_dispatch:
permissions:
  actions: read
  contents: read
jobs:
  fetch:
    runs-on: ubuntu-latest
    steps:
      - run: echo fetch
"""

RENEW = "/_actions/runtime/grants/renew"
SECOND = timedelta(seconds=1)
LATE = archive(("late.txt", b"late block one\n" * 40))


class Clock:
    """A settable stand-in for `timezone.now`."""

    def __init__(self, at):
        self.at = at

    def __call__(self):
        return self.at


def digest_of(data):
    return hashlib.sha256(data).hexdigest()


class GrantLifetimeTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({BUILD_PATH: BUILD, READER_PATH: READER}, "add workflows")
        self.build_policy = self.approve(BUILD_PATH, self.commit)
        self.reader_policy = self.approve(READER_PATH, self.commit)
        self.scopes = (f"m4-life-{n}" for n in itertools.count())
        self.beats = itertools.count(1)
        self.api = f"/_actions/api/v3/repos/{self.repo_row.owner.username}/{self.repo_row.name}"
        self.clock = None
        archive_bytes = _make_pre_main_post_bundle()
        self.bundle_digest = digest_of(archive_bytes)
        bundles.register_bundle(
            repository="lab/lifecycle",
            requested_ref=self.commit,
            resolved_commit=self.commit,
            archive_bytes=archive_bytes,
            reviewed_by=self.repo_row.owner,
        )

    # Fixture setup.

    def enroll_pool(self, **timeouts):
        pool = actions_workers.enroll_pool(
            name="linux-default",
            labels=["ubuntu-latest"],
            eligible_repos=[self.repo_row.pk],
            image_digest=IMAGE_DIGEST,
            enabled=True,
            memory_mib=4096,
            scratch_mib=16384,
            max_concurrent_jobs=4,
            **timeouts,
        )
        _sup, self.token = actions_workers.enroll_supervisor(pool, "sup-1", machine_id="m-durable")

    def run_job(self, policy, **timeouts):
        """Dispatch `policy` as the writer `alex` and run its first job. Freezes the clock."""
        if not hasattr(self, "token"):
            self.enroll_pool(**timeouts)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        running = Running(self, next(self.scopes))
        if self.clock is None:
            self.clock = Clock(timezone.now())
            self.enterContext(patch("django.utils.timezone.now", new=self.clock))
        return running

    def claim(self, running):
        return JobAttempt.objects.get(claim_id=running.claimed["claim_id"])

    def live_grants(self, running):
        rows = ActionGrant.objects.filter(claim=self.claim(running), revoked_at__isnull=True)
        return {row.kind: row for row in rows}

    def beat(self, running):
        cid = running.claimed["claim_id"]
        resp = self.sup_post(
            self.token,
            f"/api/v1/actions/supervisor/claims/{cid}/heartbeat",
            {"message_id": f"hb-{next(self.beats)}"},
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def advance(self, running, to, *, beat=True):
        """Move the clock to `to`, heartbeating every 25 seconds on the way, and at `to` unless
        `beat` is false, so the claim lease never lapses unless a test means it to."""
        self.assertGreaterEqual(to, self.clock.at)
        step = timedelta(seconds=25)
        while self.clock.at + step < to:
            self.clock.at += step
            self.beat(running)
        self.clock.at = to
        if beat:
            self.beat(running)

    def assert_lifetime(self, grant, seconds):
        # `created_at` is stamped when the row saves, just after the expiry was computed.
        lifetime = grant.expires_at - grant.created_at
        self.assertLessEqual(lifetime, timedelta(seconds=seconds))
        self.assertGreater(lifetime, timedelta(seconds=seconds) - SECOND)

    def assert_no_fixture_bytes(self, body):
        """Fails without printing `body`."""
        self.assertFalse(
            ZIP in body or b"green" in body or b"dist/app.js" in body, "fixture bytes were released"
        )

    def set_role(self, user, role):
        with transaction.atomic():
            membership.grant(
                self.repo_row, get_user_model().objects.get(username="lab"), user, role
            )

    # Probes. Each returns a status, never a credential.

    def listing(self, running):
        return self.rpc(running.runtime_token, "ListArtifacts", running.ids).status_code

    def rest(self, running):
        return self.client.get(
            self.api, HTTP_AUTHORIZATION=f"Bearer {running.github_token}"
        ).status_code

    def bundle(self, token):
        url = f"/_actions/runtime/bundles/{self.bundle_digest}"
        resp = self.client.get(url, HTTP_AUTHORIZATION=f"Bearer {token}")
        if resp.status_code == 200:
            self.assertEqual(digest_of(resp.content), self.bundle_digest)
        return resp.status_code

    def renew(self, token):
        resp = self.client.post(
            RENEW, data=b"{}", content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        return resp.status_code, (resp.json().get("token") if resp.status_code == 200 else None)

    def signed(self, running, name="dist"):
        body = {**running.ids, "name": name}
        return self.ok(running.runtime_token, "GetSignedArtifactURL", body)["signed_url"]

    def download(self, url):
        resp = self.blob("get", url)
        code = resp.get("x-ms-error-code") if resp.status_code != 200 else None
        return resp.status_code, code, digest_of(resp.content)

    def open_upload(self, running, name):
        body = {**running.ids, "name": name, "version": 4}
        return self.ok(running.runtime_token, "CreateArtifact", body)["signed_upload_url"]

    def put_block(self, url, n, data):
        return self.blob("put", f"{url}&comp=block&blockid={quote(block_id(n))}", data).status_code

    def finalize(self, running, name, body):
        payload = {
            **running.ids,
            "name": name,
            "size": str(len(body)),
            "hash": f"sha256:{digest_of(body)}",
        }
        return self.rpc(running.runtime_token, "FinalizeArtifact", payload).status_code

    def assert_refused_everywhere(self, running, transfer_token, urls):
        self.assertEqual(self.listing(running), 401)
        self.assertEqual(self.rest(running), 401)
        self.assertEqual(self.bundle(transfer_token), 401)
        self.assertEqual(self.renew(transfer_token)[0], 401)
        download, upload = urls
        self.assertEqual(self.download(download)[:2], (403, "AuthenticationFailed"))
        refused = self.blob("put", f"{upload}&comp=block&blockid={quote(block_id(1))}", b"x")
        self.assertEqual(
            (refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed")
        )

    # Role loss.

    def test_demoting_the_dispatching_writer_revokes_the_running_jobs_grants(self):
        build = self.run_job(self.build_policy)
        self.upload(build, "dist")
        download = self.signed(build)
        upload = self.open_upload(build, "late")
        self.assertEqual(self.put_block(upload, 0, LATE[:100]), 201)
        status, transfer = self.renew(build.transfer_token)
        self.assertEqual(status, 200)
        self.assertEqual(self.bundle(transfer), 200)

        # Positive control: a role change for another account leaves the running job authorized,
        # although every role change invalidates the repository's pending admissions.
        with patch("sys.stdin", io.StringIO("local-test\n")):
            call_command("create_user", "bea", "--password-stdin")
        self.write(self.url + "/access", user="bea", role="reader")
        self.write(self.url + "/access", user="bea", role="writer")
        self.assertEqual(
            (self.listing(build), self.rest(build), self.bundle(transfer)), (200, 200, 200)
        )
        self.assertEqual(self.download(download), (200, None, digest_of(ZIP)))
        self.assertEqual(ActionAttempt.objects.get(pk=build.job.attempt_id).status, "running")

        # The dispatching writer becomes a reader through the ordinary access route. The next use
        # of any grant rechecks the actor and revokes every grant of the claim.
        self.write(self.url + "/access", user="alex", role="reader")
        self.assertEqual(self.listing(build), 401)
        revoked = ActionGrant.objects.filter(claim=self.claim(build))
        self.assertFalse(revoked.filter(revoked_at__isnull=True).exists())
        self.assertEqual(
            set(revoked.exclude(revoke_reason="renewed").values_list("revoke_reason", flat=True)),
            {"grant_changed"},
        )
        self.assert_refused_everywhere(build, transfer, (download, upload))
        self.assertEqual(self.finalize(build, "late", LATE[:100]), 401)
        self.assertFalse(
            RunArtifact.objects.filter(reservation__job=build.job, filename="late").exists()
        )

        # Restoring the role does not revive revoked grants.
        self.write(self.url + "/access", user="alex", role="writer")
        self.assertEqual(
            (self.listing(build), self.rest(build), self.bundle(transfer)), (401, 401, 401)
        )

    def test_renewal_during_grace_rechecks_the_dispatchers_role_before_issuing_a_grant(self):
        build = self.run_job(self.build_policy)
        transfer = self.live_grants(build)["transfer"]
        self.advance(build, transfer.expires_at + timedelta(seconds=30))
        self.write(self.url + "/access", user="alex", role="reader")

        # Renewal must discover the demotion itself, before a different endpoint can revoke the claim.
        rows = ActionGrant.objects.filter(claim=self.claim(build))
        original = set(rows.values_list("pk", flat=True))
        self.assertFalse(rows.filter(revoked_at__isnull=False).exists())
        self.assertEqual(self.renew(build.transfer_token)[0], 401)
        self.assertEqual(set(rows.values_list("pk", flat=True)), original)
        self.assertFalse(rows.filter(revoked_at__isnull=True).exists())
        self.assertEqual(set(rows.values_list("revoke_reason", flat=True)), {"grant_changed"})

    def test_dispatcher_demotion_between_claim_and_permit_prevents_grant_issuance(self):
        self.enroll_pool()
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.build_policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200)
        claimed = self.poll(self.token, next(self.scopes))
        self.assertIsNotNone(claimed)
        cid = claimed["claim_id"]
        claim = JobAttempt.objects.get(claim_id=cid)
        self.assertEqual(claim.status, "leased")
        self.assertFalse(ActionGrant.objects.filter(job=claim.job).exists())

        self.write(self.url + "/access", user="alex", role="reader")
        with self.captureOnCommitCallbacks(execute=True):
            permit = self.sup_post(
                self.token,
                f"/api/v1/actions/supervisor/claims/{cid}/permit",
                {"message_id": f"{cid}-p"},
            )
        self.assertEqual(permit.status_code, 409)
        self.assertEqual(permit.json()["code"], "actions_authority_revoked")
        claim.refresh_from_db()
        self.assertEqual((claim.status, claim.reason), ("cancelled", "grant_changed"))
        self.assertIsNone(claim.permit_id)
        self.assertFalse(ActionGrant.objects.filter(job=claim.job).exists())

    def test_grants_are_not_issued_to_a_later_job_after_the_dispatcher_loses_push(self):
        build = self.run_job(self.build_policy)
        self.write(self.url + "/access", user="alex", role="reader")
        # The supervisor still reports the first job; its own grants no longer authenticate.
        build.finish()
        self.assertEqual(self.listing(build), 401)
        # Completion rechecks authority: the job fails for the lost grant and its dependent never queues.
        self.assertIsNone(self.poll(self.token, next(self.scopes)))
        attempt = ActionAttempt.objects.get(pk=build.job.attempt_id)
        self.assertEqual((attempt.status, attempt.reason), ("failed", "grant_changed"))
        self.assertEqual(
            dict(
                (
                    (job_id, (status, reason))
                    for job_id, status, reason in attempt.jobs.values_list(
                        "job_id", "status", "reason"
                    )
                )
            ),
            {"build": ("failed", "grant_changed"), "after": ("skipped", "needs_not_successful")},
        )
        self.assertFalse(
            ActionGrant.objects.filter(job__attempt=build.job.attempt, job__job_id="after").exists()
        )

    def test_removing_the_reader_during_a_cross_run_download_releases_no_bytes(self):
        build = self.run_job(self.build_policy)
        _, built = self.upload(build, "dist")
        build.finish()
        after = Running(self, next(self.scopes))
        after.finish()
        run = ActionRun.objects.get(pk=build.job.attempt.run_id)
        self.assertEqual(run.attempts.get().status, "succeeded")

        fetch = self.run_job(self.reader_policy)
        zipped = self.client.get(
            f"{self.api}/actions/artifacts/{built['artifact_id']}/zip",
            HTTP_AUTHORIZATION=f"Bearer {fetch.github_token}",
        )
        self.assertEqual(zipped.status_code, 302)
        location = zipped["Location"]
        real_content = artifact_store.content
        # Positive control: the same download completes while the reader keeps push access.
        self.assertEqual(self.download(location), (200, None, digest_of(ZIP)))

        def removed_while_reading(row):
            data = real_content(row)
            self.set_role("alex", "none")
            return data

        with patch.object(artifact_store, "content", side_effect=removed_while_reading):
            refused = self.blob("get", location)
        self.assertEqual(
            (refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed")
        )
        self.assert_no_fixture_bytes(refused.content)
        rows = ActionGrant.objects.filter(claim=self.claim(fetch))
        self.assertFalse(rows.filter(revoked_at__isnull=True).exists())
        # Without any role the private repository answers 404 to the actor check, which reads as a revoked credential.
        self.assertEqual(set(rows.values_list("revoke_reason", flat=True)), {"credential_revoked"})
        self.assertEqual(self.rest(fetch), 401)

    # Expiry, each cause isolated.

    def test_the_five_minute_transfer_grant_expires_alone_and_renews_only_within_grace(self):
        build = self.run_job(self.build_policy)
        self.upload(build, "dist")
        live = self.live_grants(build)
        transfer, runtime, api = live["transfer"], live["runtime"], live["api_git"]
        self.assert_lifetime(transfer, 300)
        self.assert_lifetime(runtime, 1800)
        self.assert_lifetime(api, 1800)
        self.assertLess(transfer.expires_at, self.claim(build).job_deadline_at)

        self.advance(build, transfer.expires_at - SECOND)
        self.assertEqual(self.bundle(build.transfer_token), 200)
        download = self.signed(build)

        # At its expiry the transfer grant alone stops authenticating. Expiry is not revocation.
        self.advance(build, transfer.expires_at)
        self.assertEqual(self.bundle(build.transfer_token), 401)
        self.assertEqual((self.listing(build), self.rest(build)), (200, 200))
        self.assertEqual(self.download(download), (200, None, digest_of(ZIP)))
        transfer.refresh_from_db()
        self.assertIsNone(transfer.revoked_at)

        # Within the 60-second grace a renewal rechecks the claim and issues a fresh five minutes.
        self.advance(build, transfer.expires_at + timedelta(seconds=30))
        status, fresh = self.renew(build.transfer_token)
        self.assertEqual(status, 200)
        self.assertEqual(self.bundle(fresh), 200)
        self.assertEqual(self.renew(build.transfer_token)[0], 401)
        transfer.refresh_from_db()
        self.assertEqual(transfer.revoke_reason, "renewed")
        renewed = self.live_grants(build)["transfer"]
        self.assertEqual(renewed.expires_at, self.clock.at + timedelta(seconds=300))

        # Past the grace the renewed grant can no longer renew, and the job's other grants still work.
        self.advance(build, renewed.expires_at + timedelta(seconds=61))
        self.assertEqual((self.bundle(fresh), self.renew(fresh)[0]), (401, 401))
        self.assertEqual((self.listing(build), self.rest(build)), (200, 200))
        renewed.refresh_from_db()
        self.assertIsNone(renewed.revoked_at)

    def test_a_signed_url_expires_on_its_own_while_its_grant_stays_live(self):
        build = self.run_job(self.build_policy)
        self.upload(build, "dist")
        download = self.signed(build)
        url_expiry = self.clock.at + timedelta(minutes=10)
        self.advance(build, url_expiry - SECOND)
        self.assertEqual(self.download(download), (200, None, digest_of(ZIP)))
        self.advance(build, url_expiry)
        self.assertEqual(self.download(download)[:2], (403, "AuthenticationFailed"))
        # The runtime grant that signed it is untouched: a fresh URL downloads.
        self.assertEqual(self.download(self.signed(build)), (200, None, digest_of(ZIP)))
        self.assertIsNone(self.live_grants(build)["runtime"].revoked_at)

    def test_lease_expiry_revokes_unexpired_grants(self):
        build = self.run_job(self.build_policy)
        self.upload(build, "dist")
        download = self.signed(build)
        upload = self.open_upload(build, "late")
        lease = self.claim(build).lease_expires_at
        # No heartbeat: the clock jumps straight to each instant.
        self.clock.at = lease - SECOND
        self.assertEqual(self.listing(build), 200)
        self.clock.at = lease
        self.assertEqual(self.listing(build), 401)
        rows = ActionGrant.objects.filter(claim=self.claim(build))
        self.assertEqual(set(rows.values_list("revoke_reason", flat=True)), {"lease_expired"})
        self.assertTrue(all(row.expires_at > self.clock.at for row in rows))
        self.assert_refused_everywhere(build, build.transfer_token, (download, upload))

    def test_the_job_deadline_revokes_grants_and_caps_renewal(self):
        # The run timeout counts from the run's start, so a job launched 400 seconds into the run
        # reaches its deadline 400 seconds before its grants expire.
        first = self.run_job(self.build_policy, job_timeout_seconds=1800, run_timeout_seconds=1800)
        self.advance(first, self.clock.at + timedelta(seconds=400))
        first.finish()
        build = Running(self, next(self.scopes))
        self.assertEqual(build.job.job_id, "after")
        self.upload(build, "dist")
        deadline = self.claim(build).job_deadline_at
        runtime = self.live_grants(build)["runtime"]
        self.assertLess(deadline, runtime.expires_at)

        # Renewing every few minutes keeps a transfer grant through a long transfer, but never past the deadline.
        token = build.transfer_token
        for _ in range(6):
            current = self.live_grants(build)["transfer"]
            if current.expires_at >= deadline:
                break
            self.advance(build, current.expires_at - timedelta(seconds=10))
            status, token = self.renew(token)
            self.assertEqual(status, 200)
        else:
            self.fail("Five renewals should cover the remaining 1,400 seconds")
        self.assertEqual(current.expires_at, deadline)

        self.advance(build, deadline - SECOND)
        self.assertEqual((self.listing(build), self.bundle(token)), (200, 200))
        download = self.signed(build)
        upload = self.open_upload(build, "late")
        self.advance(build, deadline + SECOND, beat=False)
        self.assertEqual(self.listing(build), 401)
        rows = ActionGrant.objects.filter(claim=self.claim(build)).exclude(revoke_reason="renewed")
        self.assertEqual(
            set(rows.values_list("revoke_reason", flat=True)), {"job_deadline_expired"}
        )
        self.assertGreater(self.claim(build).lease_expires_at, self.clock.at)
        self.assert_refused_everywhere(build, token, (download, upload))

    def test_transfers_in_progress_when_the_runtime_grant_expires_release_nothing(self):
        # A job timeout above the two-hour grant cap leaves the deadline after the grants expire.
        build = self.run_job(
            self.build_policy, job_timeout_seconds=10800, run_timeout_seconds=14400
        )
        self.upload(build, "dist")
        live = self.live_grants(build)
        runtime, api = live["runtime"], live["api_git"]
        self.assert_lifetime(runtime, 7200)
        # The permit issues both in one transaction, each from its own reading of the clock.
        self.assertLess(abs(api.expires_at - runtime.expires_at), SECOND / 2)
        expiry = max(api.expires_at, runtime.expires_at)
        self.assertLess(expiry, self.claim(build).job_deadline_at)

        self.advance(build, expiry - SECOND)
        download = self.signed(build)
        # Positive controls a second before expiry: a download whose bytes take half a second, and a whole upload.
        real_content, real_stage = artifact_store.content, artifact_store.stage_block

        def slow_read(until):
            def read(row):
                data = real_content(row)
                self.clock.at = until
                return data

            return read

        with patch.object(artifact_store, "content", side_effect=slow_read(expiry - SECOND / 2)):
            self.assertEqual(self.download(download), (200, None, digest_of(ZIP)))
        _, done = self.upload(build, "done", LATE)
        self.assertTrue(RunArtifact.objects.filter(pk=int(done["artifact_id"])).exists())
        self.clock.at = expiry - SECOND
        upload = self.open_upload(build, "late")
        self.assertEqual(self.put_block(upload, 0, LATE[:200]), 201)

        # The grant expires while the server reads the artifact: the recheck refuses every byte.
        with patch.object(artifact_store, "content", side_effect=slow_read(expiry)):
            refused = self.blob("get", download)
        self.assertEqual(
            (refused.status_code, refused["x-ms-error-code"]), (403, "AuthenticationFailed")
        )
        self.assert_no_fixture_bytes(refused.content)

        # The grant expires while a block is staged. The block was authorized when it arrived, but
        # nothing can commit or finalize it, so no artifact appears.
        self.clock.at = expiry - SECOND

        def slow_stage(reservation, block, data):
            staged = real_stage(reservation, block, data)
            self.clock.at = expiry
            return staged

        with patch.object(artifact_store, "stage_block", side_effect=slow_stage):
            self.assertEqual(self.put_block(upload, 1, LATE[200:]), 201)
        committed = self.blob(
            "put", f"{upload}&comp=blocklist", block_list(block_id(0), block_id(1))
        )
        self.assertEqual(
            (committed.status_code, committed["x-ms-error-code"]), (403, "AuthenticationFailed")
        )
        self.assertEqual(self.put_block(upload, 2, b"more"), 403)
        self.assertEqual(self.finalize(build, "late", LATE), 401)
        self.assertEqual(ArtifactReservation.objects.get(job=build.job, name="late").state, "open")
        self.assertFalse(
            RunArtifact.objects.filter(reservation__job=build.job, filename="late").exists()
        )

        # Only the grants expired: the claim, its lease and the deadline still hold, nothing was revoked.
        self.assertEqual((self.listing(build), self.rest(build)), (401, 401))
        heartbeat = self.beat(build)
        self.assertEqual((heartbeat["status"], heartbeat["timed_out"]), ("running", False))
        self.assertFalse(
            ActionGrant.objects.filter(claim=self.claim(build), revoked_at__isnull=False).exists()
        )
