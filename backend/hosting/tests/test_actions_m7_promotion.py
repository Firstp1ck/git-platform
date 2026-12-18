"""M7 item 39: promoting an Actions artifact of a passing run into a release."""

import hashlib
import io
import itertools
import json
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store
from hosting.models import ActionJob, ActionRun, Audit, RunArtifact, StoredFile

from . import test_actions_m5 as m5
from .base import client_for, git
from .test_actions_m6_access import LOG, PRODUCER, PRODUCER_PATH, make_public
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers, Running
from .test_landing import LandingCase
from .test_reviews import key


class PromotionTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        self.commit = self.commit_files({PRODUCER_PATH: PRODUCER}, "add producer")
        self.policy = self.approve(PRODUCER_PATH, self.commit)
        _pool, self.token = self.enroll()
        self.scopes = (f"m7-promote-{n}" for n in itertools.count())

    def claim_all(self, count):
        claimed = [Running(self, next(self.scopes)) for _ in range(count)]
        return {running.job.job_id: running for running in claimed}

    def produce(self, *, finish=True):
        """`build` uploads `dist`; `probe` uploads `log` and fails, which the run survives."""
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        run = ActionRun.objects.get(pk=resp.json()["id"])
        jobs = self.claim_all(2)
        _, built = self.upload(jobs["build"], "dist")
        _, probed = self.upload(jobs["probe"], "log", LOG)
        if finish:
            jobs["build"].finish()
            jobs["probe"].finish(exit_code=1)
            self.assertEqual(run.attempts.get().status, "succeeded")
        return run, int(built["artifact_id"]), int(probed["artifact_id"])

    def release(self, tag="v1", oid=None, visibility="private"):
        oid = oid or self.commit
        git(self.bare, "tag", tag, oid)
        return self.write(self.url + "/releases", tag=tag, oid=oid, title=tag, notes="", visibility=visibility)["id"]

    def listing(self, run, client=None):
        resp = (client or self.owner).get(f"{self.actions_url}/runs/{run.pk}/artifacts")
        self.assertEqual(resp.status_code, 200, resp.content)
        return {item["name"] + f"@{item['attempt_number']}": item for item in resp.json()["items"]}

    def promote(self, run, artifact_id, release_id, client=None, **overrides):
        data = {
            "request_id": key(),
            "release_id": str(release_id),
            "filename": "dist",
            "sha256": hashlib.sha256(ZIP).hexdigest(),
            "visibility": "private",
            **overrides,
        }
        return self.post(client or self.owner, f"{self.actions_url}/runs/{run.pk}/artifacts/{artifact_id}/promote", **data), data

    def test_a_passing_runs_artifact_becomes_a_release_asset_once(self):
        run, dist, log = self.produce()
        listed = self.listing(run, self.member)
        self.assertEqual(
            {name: (item["id"], item["job"], item["job_status"], item["promotable"]) for name, item in listed.items()},
            {"dist@1": (dist, "build", "succeeded", True), "log@1": (log, "probe", "failed", False)},
        )
        self.assertEqual(listed["dist@1"]["sha256"], hashlib.sha256(ZIP).hexdigest())
        release = self.release()
        resp, data = self.promote(run, dist, release)
        self.assertEqual(resp.status_code, 200, resp.content)
        asset = resp.json()["id"]
        content = self.owner.get(f"{self.url}/releases/{release}/assets/{asset}/content")
        self.assertEqual(content.content, ZIP)
        self.assertEqual(StoredFile.objects.get(pk=asset).filename, "dist")
        self.assertEqual(
            list(Audit.objects.filter(action="Promote Actions artifact").values_list("subject", flat=True)), [str(asset)]
        )
        # The same receipt replays the first answer; a new request finds the name taken.
        replayed = self.post(self.owner, f"{self.actions_url}/runs/{run.pk}/artifacts/{dist}/promote", **data)
        self.assertEqual((replayed.status_code, replayed.json()), (200, {"id": asset}))
        self.error(self.promote(run, dist, release)[0], 409, "publication_exists")
        self.assertEqual(StoredFile.objects.filter(release_id=release).count(), 1)

    def test_the_writer_confirms_what_they_reviewed(self):
        run, dist, log = self.produce()
        release = self.release()
        self.error(self.promote(run, dist, release, filename="other")[0], 409, "artifact_changed")
        self.error(self.promote(run, dist, release, sha256="0" * 64)[0], 400, "digest_mismatch")
        self.error(self.promote(run, dist, release, visibility="public")[0], 409, "visibility_changed")
        self.error(self.promote(run, dist, release + 99)[0], 404, "not_found")
        self.error(self.promote(run, log, release, filename="log")[0], 409, "artifact_not_promotable")
        self.error(self.promote(run, dist + 999, release)[0], 404, "not_found")
        other = self.commit_files({"notes.txt": "later\n"}, "later commit")
        self.error(self.promote(run, dist, self.release("v2", other))[0], 409, "source_mismatch")
        with patch("sys.stdin", io.StringIO("local-test\n")):
            call_command("create_user", "rita", "--password-stdin")
        call_command("grant", "lab/relay", "rita", "reader")
        reader = client_for("rita")
        self.assertEqual(len(self.listing(run, reader)), 2)
        self.error(self.promote(run, dist, release, reader)[0], 403, "forbidden")
        self.assertFalse(StoredFile.objects.filter(release__isnull=False).exists())

    def test_only_a_passing_run_live_artifact_for_the_current_audience_is_promotable(self):
        run, dist, _log = self.produce(finish=False)
        release = self.release()
        self.assertFalse(self.listing(run)["dist@1"]["promotable"])
        self.error(self.promote(run, dist, release)[0], 409, "artifact_not_promotable")

        run, dist, _log = self.produce()
        expires = RunArtifact.objects.get(pk=dist).expires_at
        with patch.object(timezone, "now", return_value=expires):
            self.assertFalse(self.listing(run)["dist@1"]["promotable"])
            self.error(self.promote(run, dist, release)[0], 409, "artifact_not_promotable")

        make_public(self)
        self.assertFalse(self.listing(run)["dist@1"]["promotable"])
        self.error(self.promote(run, dist, release, visibility="public")[0], 409, "artifact_not_promotable")

    def test_listing_evaluates_expiry_and_promotion_at_the_same_instant(self):
        run, dist, _log = self.produce()
        expires = RunArtifact.objects.get(pk=dist).expires_at
        with patch("hosting.actions.promotion.timezone") as clock:
            clock.now.side_effect = itertools.chain([timezone.now()], itertools.repeat(expires))
            before = self.listing(run)["dist@1"]
            after = self.listing(run)["dist@1"]
        self.assertEqual((before["expired"], before["promotable"]), (False, True))
        self.assertEqual((after["expired"], after["promotable"]), (True, False))

    def test_a_rerun_keeps_reused_output_promotable_and_retires_the_failed_one(self):
        run, dist, old_log = self.produce()
        resp = self.owner.post(
            f"{self.actions_url}/runs/{run.pk}/rerun",
            json.dumps({"request_id": key(), "failed": True}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(any(item["promotable"] for item in self.listing(run).values()))
        probe = self.claim_all(1)["probe"]
        _, probed = self.upload(probe, "log", LOG)
        probe.finish()
        self.assertEqual(run.attempts.order_by("-attempt_number").first().status, "succeeded")
        self.assertTrue(ActionJob.objects.filter(attempt__run=run, job_id="build", reused_from__isnull=False).exists())
        listed = self.listing(run)
        self.assertEqual(
            {name: item["promotable"] for name, item in listed.items()},
            {"dist@1": True, "log@1": False, "log@2": True},
        )
        self.assertEqual((listed["dist@1"]["id"], listed["log@1"]["id"]), (dist, old_log))
        release = self.release()
        self.assertEqual(self.promote(run, dist, release)[0].status_code, 200)
        log_digest = hashlib.sha256(LOG).hexdigest()
        self.error(self.promote(run, old_log, release, filename="log", sha256=log_digest)[0], 409, "artifact_not_promotable")
        resp, _ = self.promote(run, int(probed["artifact_id"]), release, filename="log", sha256=log_digest)
        self.assertEqual(resp.status_code, 200, resp.content)

    def rerun_failed(self, run):
        resp = self.owner.post(
            f"{self.actions_url}/runs/{run.pk}/rerun",
            json.dumps({"request_id": key(), "failed": True}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        return self.claim_all(1)["probe"]

    def test_a_rerun_after_a_visibility_change_does_not_promote_older_output(self):
        run, dist, _log = self.produce()
        make_public(self)
        probe = self.rerun_failed(run)
        _, probed = self.upload(probe, "log", LOG)
        probe.finish()
        self.assertEqual(run.attempts.order_by("-attempt_number").first().status, "succeeded")
        listed = self.listing(run)
        self.assertEqual({name: item["promotable"] for name, item in listed.items()}, {"dist@1": False, "log@1": False, "log@2": True})
        release = self.release(visibility="public")
        self.error(self.promote(run, dist, release, visibility="public")[0], 409, "artifact_not_promotable")
        log_digest = hashlib.sha256(LOG).hexdigest()
        resp, _ = self.promote(run, int(probed["artifact_id"]), release, filename="log", sha256=log_digest, visibility="public")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_a_name_resolves_to_its_newest_attempt(self):
        run, dist, _log = self.produce()
        probe = self.rerun_failed(run)
        _, shadow = self.upload(probe, "dist", LOG)
        probe.finish()
        listed = self.listing(run)
        self.assertEqual((listed["dist@1"]["promotable"], listed["dist@2"]["promotable"]), (False, True))
        release = self.release()
        self.error(self.promote(run, dist, release)[0], 409, "artifact_not_promotable")
        resp, _ = self.promote(run, int(shadow["artifact_id"]), release, sha256=hashlib.sha256(LOG).hexdigest())
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_a_name_a_release_asset_cannot_hold_is_not_promotable(self):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch(self.policy["id"], ref=self.commit)
        run = ActionRun.objects.get(pk=resp.json()["id"])
        jobs = self.claim_all(2)
        names = ("dist+linux", "rélease", ".dist", "dist.")
        ids = {name: int(self.upload(jobs["build"], name)[1]["artifact_id"]) for name in names}
        _, plain = self.upload(jobs["probe"], "plain")
        jobs["build"].finish()
        jobs["probe"].finish()
        listed = self.listing(run)
        self.assertEqual({name: listed[f"{name}@1"]["promotable"] for name in (*names, "plain")}, {**dict.fromkeys(names, False), "plain": True})
        release = self.release()
        for name in names:
            self.error(self.promote(run, ids[name], release, filename=name)[0], 409, "artifact_name_unsupported")
        self.assertFalse(StoredFile.objects.filter(release_id=release).exists())
        resp, _ = self.promote(run, int(plain["artifact_id"]), release, filename="plain")
        self.assertEqual(resp.status_code, 200, resp.content)

    def test_a_purged_artifact_is_not_promotable(self):
        run, dist, _log = self.produce()
        release = self.release()
        RunArtifact.objects.filter(pk=dist).update(purged=True)
        self.assertFalse(self.listing(run)["dist@1"]["promotable"])
        self.error(self.promote(run, dist, release)[0], 409, "artifact_not_promotable")

    def test_bytes_that_no_longer_match_their_digest_are_not_published(self):
        run, dist, _log = self.produce()
        release = self.release()
        with patch.object(artifact_store, "content", return_value=b"PK" + ZIP[2:-1] + b"!"):
            resp, _ = self.promote(run, dist, release)
        self.assertEqual(resp.status_code, 503, resp.content)
        self.assertFalse(StoredFile.objects.filter(release_id=release).exists())

    def test_a_visibility_change_while_reading_stops_the_copy(self):
        run, dist, _log = self.produce()
        release = self.release()
        original = artifact_store.content

        def change_then_read(row):
            make_public(self)
            return original(row)

        with patch.object(artifact_store, "content", change_then_read):
            self.error(self.promote(run, dist, release)[0], 409, "visibility_changed")
        self.assertFalse(StoredFile.objects.filter(release_id=release).exists())
