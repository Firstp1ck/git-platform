import hashlib
import json
import os
import time
import unittest
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import Client, override_settings
from django.utils import timezone

from hosting import artifact_store, runner
from hosting.models import RunArtifact

from . import test_spaces
from .base import git
from .test_automation import AutomationCase, step
from .test_reviews import key

BODY = b"\x00\xffprivate\x80"


def build(code="pass", filename="build.bin", name="one", **extra):
    return step(code, name) | {"artifact": {"filename": filename, **extra}}


class ArtifactTests(AutomationCase):
    preview = test_spaces.SpaceTests.preview
    change = test_spaces.SpaceTests.change

    def start(self, **scope):
        self.repo_row.refresh_from_db()
        self.flow = self.publish(steps=[build(**scope)])
        self.pk = self.dispatch(self.flow)
        self.path = f"{self.runs}/{self.pk}/artifacts"
        self.file = self.path + "/1"
        self.content = self.file + "/content"
        self.job = runner.claim(self.repo_row)
        self.job.steps[0].update(status="success", exit_code=0, duration_ms=5)

    def finish(self, reason=None):
        capture = runner.Capture(artifacts={"one": BODY})
        runner.publish(self.job, reason, capture, time.monotonic() + 20)

    def test_validation_and_reuse(self):
        reusable = self.publish("shared", triggers=[], interval=0, steps=[build()])
        for commands in (
            [build(filename="../leak")],
            [build(filename="/tmp/file")],
            [build(filename="x\n")],
            [build(filename="")],
            [build(space="a" * 32, version=True)],
            [build(space="a" * 32, version=1)],
            [build(path="other")],
            [{"uses": reusable}, build(name="two")],
        ):
            response = self.post(
                self.owner,
                self.flows + "/validate",
                name="check",
                version="0",
                definition=json.dumps(self.definition | {"steps": commands}),
            )
            self.error(response, 400, "invalid_input")

    def test_public_member_only_integrity_and_revocation(self):
        self.change("mode", mode="public", name="lab/relay", seal="")
        self.start()
        self.finish()
        guest = Client(HTTP_HOST="127.0.0.1:8000")
        for path in (self.path, self.file, self.content):
            self.error(guest.get(path), 401, "auth_required")
        (item,) = self.member.get(self.path).json()["items"]
        self.assertEqual(item["sha256"], hashlib.sha256(BODY).hexdigest())
        result = self.member.get(self.content)
        self.assertEqual(result.content, BODY)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.headers["Content-Disposition"], 'attachment; filename="build.bin"')
        self.error(self.owner.get(self.content.replace("/runs/1/", "/runs/2/")), 404, "not_found")
        raw = artifact_store.path(self.job, "one")
        self.assertEqual(raw.stat().st_mode & 0o777, 0o600)
        raw.write_bytes(b"x" * len(BODY))
        self.error(self.owner.get(self.content), 503, "service_unavailable")
        raw.write_bytes(BODY)
        original = artifact_store.read

        def revoke(row):
            response = original(row)
            call_command("revoke", "lab/relay", "alex")
            return response

        with patch.object(artifact_store, "read", revoke):
            self.error(self.member.get(self.content), 403, "forbidden")
        self.error(self.member.get(self.path), 403, "forbidden")

    def test_expiry_purge_and_promotion(self):
        self.start()
        self.finish()
        row = RunArtifact.objects.get()
        self.assertEqual(self.member.get(self.content).content, BODY)
        git(self.bare, "tag", "v1", self.base)
        self.write(
            self.url + "/releases",
            tag="v1",
            oid=self.base,
            title="First",
            notes="",
            visibility="private",
        )
        promote = self.file + "/promote"
        data = dict(release_id="1", sha256=row.sha256, visibility="private", request_id=key())
        self.error(
            self.post(self.owner, promote, **dict(data, visibility="public")),
            409,
            "visibility_changed",
        )
        self.error(
            self.post(self.owner, promote, **dict(data, sha256="0" * 64)), 400, "digest_mismatch"
        )
        git(self.bare, "tag", "v2", self.head)
        self.write(
            self.url + "/releases",
            tag="v2",
            oid=self.head,
            title="Different build",
            notes="",
            visibility="private",
        )
        self.error(
            self.post(self.owner, promote, **dict(data, release_id="2")), 409, "source_mismatch"
        )
        self.assertEqual(self.write(promote, **data), {"id": 1})
        with patch.object(timezone, "now", return_value=row.expires_at):
            self.error(self.member.get(self.content), 410, "artifact_expired")
            self.assertIsNotNone(self.owner.get(self.file).json()["removed_at"])
            runner.purge(self.repo_row)
            self.assertFalse(artifact_store.path(self.job, "one").exists())
            self.assertEqual(self.write(promote, **data), {"id": 1})
            self.assertEqual(
                self.owner.get(self.url + "/releases/1/assets/1/content").content, BODY
            )
        self.error(self.member.get(self.content), 410, "artifact_expired")
        with self.assertRaises(IntegrityError), transaction.atomic():
            RunArtifact.objects.update(filename="renamed")

    @override_settings(ARTIFACT_BYTES=2)
    def test_quota_and_stale_source(self):
        self.start()
        self.finish()
        self.assertEqual(self.data(self.pk)["reason"], "artifact_quota")
        self.dispatch(self.flow)
        self.job = runner.claim(self.repo_row)
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        self.finish()
        self.assertEqual(self.data(self.job.pk)["status"], "stale")
        self.assertFalse(RunArtifact.objects.exists())
        self.assertFalse((self.root / "artifacts").exists())

    def test_publication_sync_failure_leaves_no_visible_output(self):
        self.start()
        with (
            patch.object(artifact_store.layout, "sync", side_effect=OSError),
            self.assertRaises(OSError),
        ):
            self.finish()
        self.assertFalse(RunArtifact.objects.exists())
        self.assertEqual(self.data(self.pk)["status"], "running")
        self.assertEqual(self.member.get(self.path).json(), {"items": []})
        self.operate("reconcile_automation")
        self.assertFalse(artifact_store.path(self.job, "one").exists())

    def test_interrupted_write_cleanup(self):
        self.start()
        file = artifact_store.path(self.job, "one", create=True)
        file.write_bytes(BODY)
        self.operate("reconcile_automation")
        self.assertFalse(file.exists())
        self.assertEqual(self.owner.get(self.path).json(), {"items": []})

    def hybrid(self):
        self.change("mode", mode="hybrid", name="lab/relay", seal="")
        self.sid = self.change("create", name="Editorial", base="")
        self.space = self.url + "/spaces/" + self.sid
        self.start(space=self.sid, version=self.owner.get(self.space).json()["version"])

    def test_old_worker_cannot_bypass_output_requirement(self):
        self.start()
        with self.assertRaisesRegex(IntegrityError, "artifact_complete"), transaction.atomic():
            runner.finish(self.job, "success", None)

    def test_new_space_artifact_invalidates_invite_preview(self):
        self.hybrid()
        invite = self.preview("invite", self.sid, user="alex", team="", role="viewer").json()
        self.finish()
        self.error(
            self.post(
                self.owner,
                self.url + "/space-confirm",
                request_id=key(),
                plan=invite["plan"],
                sha256=invite["sha256"],
            ),
            409,
            "plan_changed",
        )
        self.error(self.member.get(self.content), 404, "not_found")

    def test_space_version_changes_during_run(self):
        self.hybrid()
        self.change("invite", self.sid, user="alex", team="", role="viewer")
        self.finish()
        self.assertEqual(self.data(self.pk)["reason"], "artifact_audience")
        self.assertFalse(RunArtifact.objects.exists())

    def test_space_viewer_without_project_membership(self):
        self.hybrid()
        self.finish()
        call_command("revoke", "lab/relay", "alex")
        self.change("invite", self.sid, user="alex", team="", role="viewer")
        self.error(self.member.get(self.path), 403, "forbidden")
        download = self.space + "/artifacts/1/content"
        self.assertEqual(self.member.get(download).content, BODY)
        self.change("mode", mode="public", name="lab/relay", seal=self.sid)
        self.error(self.member.get(download), 404, "not_found")

    def test_space_audience(self):
        self.hybrid()
        self.finish()
        self.assertNotIn(self.sid, self.member.get(self.flows).content.decode())
        self.assertIn(self.sid, self.owner.get(self.flows).content.decode())
        self.assertEqual(self.member.get(self.path).json()["items"], [])
        self.error(self.member.get(self.content), 404, "not_found")
        target = self.space + "/artifacts"
        self.error(self.member.get(target), 404, "not_found")
        self.change("invite", self.sid, user="alex", team="", role="viewer")
        self.assertEqual(self.member.get(target).json()["items"][0]["audience"], "space")
        self.assertEqual(self.member.get(target + "/1/content").content, BODY)
        self.error(
            self.post(
                self.owner,
                self.file + "/promote",
                request_id=key(),
                visibility="public",
                sha256=hashlib.sha256(BODY).hexdigest(),
                release_id="1",
            ),
            404,
            "not_found",
        )
        self.change("remove", self.sid, user="alex")
        self.error(self.member.get(target + "/1/content"), 404, "not_found")
        self.error(self.member.get(self.content), 404, "not_found")


@unittest.skipUnless(os.environ.get("GIT_PLATFORM_RUNNER") == "1", "requires operator sandbox")
class SandboxArtifactTests(AutomationCase):
    def test_cleanup_backlog_defers_jobs_until_quota_is_available(self):
        declaration = build("open('/tmp/build.bin','w').write('one')")
        flow = self.publish(steps=[declaration])
        for _ in range(2):
            self.dispatch(flow)
            self.process()
        pk = self.dispatch(flow)
        with (
            patch.object(artifact_store, "PURGE_BATCH", 1),
            patch.object(
                timezone, "now", return_value=RunArtifact.objects.latest("expires_at").expires_at
            ),
        ):
            self.process()
            self.assertEqual(self.data(pk)["status"], "waiting")
            self.assertEqual(RunArtifact.objects.filter(purged=False).count(), 1)
        with (
            override_settings(ARTIFACT_BYTES=3),
            patch.object(
                timezone, "now", return_value=RunArtifact.objects.latest("expires_at").expires_at
            ),
        ):
            self.process()
        self.assertEqual(self.data(pk)["status"], "success")

    def test_collect_binary_and_keep_logs_separate(self):
        command = build(f"open('/tmp/build.bin','wb').write({BODY!r});print('done')")
        pk = self.dispatch(self.publish(steps=[command]))
        self.process()
        self.assertEqual(self.data(pk)["status"], "success", self.data(pk))
        self.assertEqual(self.log(pk)["chunks"], [{"step": "one", "text": "done\n"}])
        self.assertEqual(self.member.get(f"{self.runs}/{pk}/artifacts/1/content").content, BODY)

    def test_fail_closed(self):
        for i, code in enumerate(
            (
                "pass",
                "open('/tmp/build.bin','w').close()",
                "import os;os.symlink('/src/notes.txt','/tmp/build.bin')",
                "import os;os.mkfifo('/tmp/build.bin')",
            )
        ):
            pk = self.dispatch(self.publish("test" + str(i), steps=[build(code)]))
            self.process()
            self.assertEqual(self.data(pk)["reason"], "artifact_invalid", self.data(pk))
        pk = self.dispatch(
            self.publish(
                "later",
                steps=[
                    build("open('/tmp/build.bin','w').write('kept?')"),
                    step("raise SystemExit(1)", "later"),
                ],
            )
        )
        self.process()
        self.assertEqual(self.data(pk)["reason"], "exit")
        self.assertFalse(RunArtifact.objects.exists())
