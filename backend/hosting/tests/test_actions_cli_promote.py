"""Exercise the gp promotion examples against real Actions and release endpoints."""

import hashlib
from argparse import Namespace
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store
from hosting.models import Audit, StoredFile

from . import test_actions_m5 as m5
from .base import git
from .test_actions_cli_contract import EXAMPLES, cli_validator
from .test_actions_m6_access import PRODUCER
from .test_actions_m6_artifact_rpc import Running
from .test_landing import LandingCase
from .test_reviews import key

CONTENT = b"build"


class PromotionCliTests(m5.M5Helpers, LandingCase):
    def release(self, tag, oid):
        git(self.bare, "tag", tag, oid)
        return self.write(
            self.url + "/releases", tag=tag, oid=oid, title=tag, notes="", visibility="private"
        )["id"]

    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            attempt, self.token = self.start(PRODUCER)
        jobs = {job.job.job_id: job for job in (Running(self, "build"), Running(self, "probe"))}
        upload = artifact_store.reserve(
            jobs["build"].job, "dist", len(CONTENT), content_type="application/octet-stream"
        )
        artifact_store.append(upload, 0, CONTENT)
        self.source = artifact_store.finalize(
            upload, size=len(CONTENT), sha256=hashlib.sha256(CONTENT).hexdigest(), archive=False
        )
        jobs["build"].finish()
        jobs["probe"].finish()
        self.path = f"{self.actions_url}/runs/{attempt.run_id}/artifacts/{self.source.pk}/promote"
        self.release_id = self.release("v1", attempt.run.source_commit)
        self.body = dict(EXAMPLES["artifact_promote_request"], release_id=str(self.release_id))

    def promote(self, **changes):
        return self.post(self.member, self.path, **dict(self.body, **changes))

    def test_replay_survives_source_purge_but_requires_writer_access(self):
        response = self.promote()
        self.assertEqual(response.status_code, 200, response.content)
        receipt = response.json()
        cli = cli_validator()
        args = Namespace(action="actions_artifact_promote")
        self.assertTrue(cli.validate(args, receipt))
        example = EXAMPLES["artifact_promoted"]
        self.assertTrue(cli.validate(args, example))
        asset = StoredFile.objects.get(release_id=self.release_id)
        self.assertEqual(receipt, dict(example, id=asset.pk))
        self.assertEqual(asset.filename, "dist")
        self.error(self.promote(request_id=key()), 409, "publication_exists")
        self.error(self.promote(filename="other"), 409, "request_id_conflict")

        stored = artifact_store.installed_path(self.source.reservation)
        self.assertTrue(stored.exists())
        with patch.object(timezone, "now", return_value=self.source.expires_at):
            artifact_store.purge(self.repo_row)
        self.assertFalse(stored.exists())
        self.error(self.promote(request_id=key()), 409, "artifact_not_promotable")
        replay = self.promote()
        self.assertEqual((replay.status_code, replay.json()), (200, receipt))
        content = self.member.get(
            f"{self.url}/releases/{self.release_id}/assets/{asset.pk}/content"
        )
        self.assertEqual((content.status_code, content.content), (200, CONTENT))
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.promote(), 403, "forbidden")
        self.assertEqual(StoredFile.objects.filter(release_id=self.release_id).count(), 1)
        self.assertEqual(
            Audit.objects.get(action="Promote Actions artifact").subject, str(asset.pk)
        )

    def test_confirmations_and_expiry_fail_before_publication(self):
        other = self.release("v2", self.commit_files({"notes.txt": "later\n"}, "later commit"))
        self.error(self.promote(release_id=str(other)), 409, "source_mismatch")
        self.error(self.promote(visibility="public"), 409, "visibility_changed")
        self.error(self.promote(filename="Dist"), 409, "artifact_changed")
        self.error(self.promote(sha256="0" * 64), 400, "digest_mismatch")
        with patch.object(timezone, "now", return_value=self.source.expires_at):
            self.error(self.promote(), 409, "artifact_not_promotable")
        self.assertFalse(StoredFile.objects.filter(release__isnull=False).exists())
        self.assertFalse(Audit.objects.filter(action="Promote Actions artifact").exists())
