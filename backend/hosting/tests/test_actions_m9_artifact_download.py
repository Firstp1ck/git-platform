"""Member downloads of verified Actions output."""

import hashlib
import io
from unittest.mock import patch

from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from hosting import artifact_store
from hosting.models import (
    ActionAttempt,
    ActionGrant,
    ActionJob,
    ActionRun,
    ArtifactReservation,
    Audit,
    Receipt,
    RunArtifact,
    StoredFile,
    Token,
)

from . import test_actions_m5 as m5
from .base import client_for
from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_actions_m6_access import LOG, PRODUCER, make_public
from .test_actions_m6_artifact_rpc import ZIP, ArtifactRpcHelpers, Running
from .test_landing import LandingCase
from .test_reviews import key


def records():
    return {
        model: list(model.objects.order_by("pk").values())
        for model in (
            ActionRun,
            ActionAttempt,
            ActionJob,
            ActionGrant,
            ArtifactReservation,
            RunArtifact,
            StoredFile,
            Receipt,
            Audit,
        )
    }


class ArtifactDownloadTests(ArtifactRpcHelpers, m5.M5Helpers, LandingCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(ACTIONS_ENABLED=True))
        with self.captureOnCommitCallbacks(execute=True):
            attempt, self.token = self.start(PRODUCER)
        self.run_url = f"{self.actions_url}/runs/{attempt.run_id}"
        jobs = [Running(self, f"m9-download-{i}") for i in range(2)]
        producers = {job.job.job_id: job for job in jobs}
        self.dist = self.upload(producers["build"], "rélease+linux")[1]["artifact_id"]
        self.log = self.upload(producers["probe"], "log", LOG)[1]["artifact_id"]
        producers["build"].finish()
        producers["probe"].finish(exit_code=1)
        with patch("sys.stdin", io.StringIO("local-test\n")):
            call_command("create_user", "rita", "--password-stdin")
        call_command("grant", "lab/relay", "rita", "reader")
        self.reader = client_for("rita")

    def path(self, artifact):
        return f"{self.run_url}/artifacts/{artifact}/content"

    def test_reader_download(self):
        before = records()
        listed = self.reader.get(self.run_url + "/artifacts").json()["items"]
        self.assertEqual(
            {str(row["id"]): row["promotable"] for row in listed},
            {self.dist: False, self.log: False},
        )
        response = self.reader.get(self.path(self.dist))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.content, ZIP)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertEqual(response["Content-Length"], str(len(ZIP)))
        self.assertEqual(response["X-Content-SHA256"], hashlib.sha256(ZIP).hexdigest())
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(
            response["Content-Disposition"], f'attachment; filename="artifact-{self.dist}"'
        )
        self.error(self.reader.get(self.path(self.log)), 409, "artifact_not_downloadable")
        self.assertEqual(records(), before)

    def stored(self):
        return artifact_store.installed_path(RunArtifact.objects.get(pk=self.dist).reservation)

    def during_read(self, change):
        original = artifact_store.content

        def read(row):
            try:
                return original(row)
            finally:
                change()

        with patch.object(artifact_store, "content", read):
            return self.reader.get(self.path(self.dist))

    def rerun(self):
        response = self.post(self.owner, self.run_url + "/rerun", request_id=key(), failed=True)
        self.assertEqual(response.status_code, 200, response.content)

    def test_reject_unknown_run_artifact_and_query_before_storage(self):
        path = self.path(self.dist)
        other = self.post(self.owner, "/api/v1/repos", name="other").json()["id"]
        foreign = path.replace(self.url, f"/api/v1/repos/{other}")
        with patch.object(artifact_store, "content") as read:
            self.error(self.owner.get(foreign), 404, "not_found")
            self.error(self.reader.post(path), 404, "not_found")
            self.error(self.reader.get(path + "?name=dist"), 400, "invalid_input")
            self.error(self.reader.get(self.path(99999)), 404, "not_found")
            self.error(
                self.reader.get(path.replace(self.run_url, self.actions_url + "/runs/99999")),
                404,
                "not_found",
            )
            read.assert_not_called()

    def test_public_visitors_and_changed_audience(self):
        make_public(self)
        call_command("revoke", "lab/relay", "rita")
        with patch.object(artifact_store, "content") as read:
            self.error(self.client.get(self.path(self.dist)), 401, "auth_required")
            self.error(self.reader.get(self.path(self.dist)), 403, "forbidden")
            self.error(self.owner.get(self.path(self.dist)), 409, "artifact_not_downloadable")
            read.assert_not_called()
        self.rerun()
        probe = Running(self, "m9-new-audience")
        new = self.upload(probe, "new", LOG)[1]["artifact_id"]
        probe.finish()
        self.assertEqual(self.owner.get(self.path(new)).content, LOG)
        self.error(self.owner.get(self.path(self.dist)), 409, "artifact_not_downloadable")

    def test_scoped_read_token_must_match_the_repository(self):
        other = self.post(self.owner, "/api/v1/repos", name="other").json()["id"]
        path = self.path(self.dist)
        session = sign_in()
        for repo_id in (self.repo_row.pk, other):
            token = self.post(session, TOKENS, **issuance(repo_id=str(repo_id))).json()["token"]
            response = bearer(token).get(path)
            if repo_id == self.repo_row.pk:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, ZIP)
            else:
                self.error(response, 404, "repository_not_found")

    def test_mode_generation_change_alone_discards_verified_bytes(self):
        def change_mode_version():
            mode = self.repo_row.mode_record
            mode.version += 1
            mode.save(update_fields=["version"])

        self.error(self.during_read(change_mode_version), 409, "artifact_not_downloadable")
        with patch.object(artifact_store, "content") as read:
            self.error(self.reader.get(self.path(self.dist)), 409, "artifact_not_downloadable")
            read.assert_not_called()

    def test_revoked_credentials_discard_verified_bytes(self):
        response = self.during_read(lambda: Token.objects.filter(user__username="rita").delete())
        self.error(response, 401, "invalid_credentials")

    def test_lost_membership_discards_verified_bytes(self):
        response = self.during_read(lambda: call_command("revoke", "lab/relay", "rita"))
        self.error(response, 404, "repository_not_found")

    def test_lost_membership_takes_precedence_over_a_missing_file(self):
        self.stored().unlink()
        response = self.during_read(lambda: call_command("revoke", "lab/relay", "rita"))
        self.error(response, 404, "repository_not_found")

    def test_visibility_change_during_read(self):
        self.error(self.during_read(lambda: make_public(self)), 503, "service_unavailable")
        self.error(self.reader.get(self.path(self.dist)), 409, "artifact_not_downloadable")

    def test_corruption_and_truncation(self):
        path = self.stored()
        path.chmod(0o600)
        before = records()
        for body in (b"x" * len(ZIP), ZIP[:-1]):
            path.write_bytes(body)
            self.error(self.reader.get(self.path(self.dist)), 503, "service_unavailable")
        self.assertEqual(records(), before)

    def test_expiry_and_purge(self):
        row = RunArtifact.objects.get(pk=self.dist)
        with patch.object(timezone, "now", return_value=row.expires_at):
            self.error(self.reader.get(self.path(self.dist)), 410, "artifact_expired")
        response = self.during_read(
            lambda: RunArtifact.objects.filter(pk=row.pk).update(purged=True)
        )
        self.error(response, 410, "artifact_expired")
        self.error(self.reader.get(self.path(self.dist)), 410, "artifact_expired")

    def test_rerun_interrupts_download_then_reuses_successful_producer(self):
        self.error(self.during_read(self.rerun), 409, "artifact_not_downloadable")
        probe = Running(self, "m9-reuse")
        probe.finish()
        self.assertEqual(self.reader.get(self.path(self.dist)).content, ZIP)
        self.error(self.reader.get(self.path(self.log)), 409, "artifact_not_downloadable")

    def test_newer_output_shadows_reused_output_without_substitution(self):
        self.rerun()
        probe = Running(self, "m9-shadow")
        new = self.upload(probe, "rélease+linux", LOG)[1]["artifact_id"]
        probe.finish()
        self.error(self.reader.get(self.path(self.dist)), 409, "artifact_not_downloadable")
        self.assertEqual(self.reader.get(self.path(new)).content, LOG)
