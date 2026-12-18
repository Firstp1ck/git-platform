"""Private source transfers from an actual dispatched, permitted job."""

import base64
import hashlib
import io
import zipfile
from datetime import datetime, timedelta
from unittest.mock import patch

from django.core.handlers.wsgi import WSGIRequest
from django.db.models import F
from django.test import override_settings
from django.utils import timezone

from hosting.actions import git_compat, grants, source_snapshot
from hosting.models import ActionGrant, Grant, Receipt, Repository, RepositoryMode

from .base import git
from .test_actions_m5 import M5Helpers
from .test_actions_m6_artifact_rpc import Running
from .test_actions_m8_forks import ForkCase
from .test_actions_source_approvals import WORKFLOW, SourceApprovalCase


@override_settings(ACTIONS_ENABLED=True)
class SourceGrantTests(SourceApprovalCase):
    enroll = M5Helpers.enroll
    poll = M5Helpers.poll
    sup_post = M5Helpers.sup_post
    dispatch = M5Helpers.dispatch

    def start(self):
        self.pool, self.token = self.enroll()
        response = self.dispatch(self.policy["id"], client=self.owner)
        self.assertEqual(response.status_code, 200, response.content)
        self.running = Running(self, "source-job")
        self.parent = ActionGrant.objects.get(job=self.running.job, kind="api_git")
        self.issue_url = f"/_actions/sources/{self.source_id}/{self.base}/grant"
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.running.github_token}"}

    def issue(self):
        response = self.client.generic("POST", self.issue_url, **self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        return response.json()

    def test_issue(self):
        approval = self.approved_source()
        self.start()
        result = self.issue()
        self.assertEqual(result["approval_id"], approval["id"])
        self.assertEqual(
            set(result), {"token", "approval_id", "source_repo", "source_commit", "expires_at"}
        )
        self.assertEqual(result["source_repo"], self.source_id)
        self.assertEqual(result["source_commit"], self.base)
        self.assertRegex(result["token"], r"^gpsrc1_[0-9a-f]{96}\Z")
        expires = datetime.fromisoformat(result["expires_at"])
        self.assertLessEqual(expires, timezone.now() + timedelta(seconds=300))
        self.assertLessEqual(expires, self.parent.expires_at)
        self.assertLessEqual(expires, self.parent.claim.job_deadline_at)
        self.assertGreater(expires, timezone.now())
        self.count(1)

    def count(self, expected):
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.request_count, expected)

    def ready(self):
        self.approval = self.approved_source()["id"]
        self.start()
        self.url = f"/_actions/sources/{self.approval}"
        self.archive = self.url + "/archive"
        self.remote = self.url + "/snapshot.git"
        self.discovery = self.remote + "/info/refs?service=git-upload-pack"
        self.upload = self.remote + "/git-upload-pack"
        self.secret = self.issue()["token"]
        self.headers = {"HTTP_AUTHORIZATION": f"Bearer {self.secret}"}

    def refused(self, response, status=403):
        self.assertEqual(response.status_code, status)
        self.assertEqual(set(response.json()), {"code", "detail"})
        self.assertNotIn("Location", response)
        for value in (
            self.base,
            self.running.github_token,
            getattr(self, "secret", "gpsrc1_"),
            "notes.txt",
            "relay",
            "://",
        ):
            self.assertNotIn(value.encode(), response.content)

    def test_zip_after_branch_move_and_no_persistence(self):
        self.ready()
        receipts = Receipt.objects.count()
        parents = ActionGrant.objects.count()
        git(self.work, "push", str(self.source_bare), f"{self.head}:refs/heads/main")
        before = set(self.root.iterdir())
        response = self.client.get(self.archive, **self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(int(response["Content-Length"]), len(response.content))
        self.assertEqual(response["X-Content-SHA256"], hashlib.sha256(response.content).hexdigest())
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertEqual(archive.namelist(), ["notes.txt"])
            self.assertEqual(archive.read("notes.txt"), b"first\nbefore\nlast\n")
        self.assertEqual(self.client.get(self.archive, **self.headers).content, response.content)
        self.assertEqual(self.issue()["approval_id"], self.approval)
        self.count(4)
        self.assertEqual(Receipt.objects.count(), receipts)
        self.assertEqual(ActionGrant.objects.count(), parents)
        self.assertEqual(set(self.root.iterdir()), before)

    def fetch(self, oid=None):
        want = f"want {oid or self.base}\n".encode()
        data = f"{len(want) + 4:04x}".encode() + want + b"00000009done\n"
        return self.client.post(
            self.upload, data, content_type="application/x-git-upload-pack-request", **self.headers
        )

    def test_git_discovery_and_pack_share_quota_with_issuance(self):
        self.ready()
        raw = base64.b64encode(f"x-access-token:{self.secret}".encode()).decode()
        response = self.client.get(self.discovery, HTTP_AUTHORIZATION=f"Basic {raw}")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"{self.base} refs/heads/snapshot".encode(), response.content)
        self.assertNotIn(b"refs/heads/main", response.content)
        self.assertEqual(response["Content-Type"], "application/x-git-upload-pack-advertisement")
        self.count(2)
        response = self.fetch()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/x-git-upload-pack-result")
        self.assertIn(b"PACK", response.content)
        self.count(3)
        with patch.object(grants, "API_RATE_LIMIT_PER_GRANT", 4):
            self.assertEqual(self.fetch().status_code, 200)
            self.refused(self.fetch())
            self.refused(self.client.generic("POST", self.issue_url, **self.auth))
            self.count(4)

    def test_unapproved_want_is_withheld(self):
        self.ready()
        git(self.work, "push", str(self.source_bare), f"{self.head}:refs/heads/main")
        response = self.fetch(self.head)
        self.refused(response, 503)
        self.assertNotIn(self.head.encode(), response.content)

    def test_permit_without_launch_ack_is_insufficient(self):
        self.approved_source()
        self.pool, self.token = self.enroll()
        response = self.dispatch(self.policy["id"], client=self.owner)
        self.assertEqual(response.status_code, 200)
        claim = self.poll(self.token, "prelaunch")["claim_id"]
        permit = self.sup_post(
            self.token,
            f"/api/v1/actions/supervisor/claims/{claim}/permit",
            {"message_id": f"{claim}-p"},
        )
        self.assertEqual(permit.status_code, 200)
        response = self.client.generic(
            "POST",
            f"/_actions/sources/{self.source_id}/{self.base}/grant",
            HTTP_AUTHORIZATION="Bearer " + permit.json()["grants"]["github_token"],
        )
        self.assertEqual(response.status_code, 403)

    def test_absent_wsgi_content_length_on_bodyless_requests(self):
        self.ready()
        for path in (self.archive, self.discovery):
            with self.subTest(path=path):
                response = self.client.get(path, CONTENT_LENGTH="", **self.headers)
                self.assertEqual(response.status_code, 200)
                self.refused(self.client.get(path, CONTENT_LENGTH="", **self.auth), 401)
                self.refused(self.client.get(path, CONTENT_LENGTH="1", **self.headers), 400)
                self.refused(
                    self.client.get(path, HTTP_TRANSFER_ENCODING="chunked", **self.headers), 400
                )

    def test_exact_routes_and_credential_separation(self):
        self.ready()
        for header in (
            "",
            "Basic !!!",
            "Basic YTpi",
            "Bearer " + self.secret.upper(),
            "Token " + self.secret,
            "Bearer " + self.secret + " ",
            "Bearer gpsrc1_" + "f" * 96,
            self.auth["HTTP_AUTHORIZATION"],
            "Bearer " + self.running.transfer_token,
        ):
            self.refused(self.client.get(self.archive, HTTP_AUTHORIZATION=header), 401)
        self.refused(self.client.generic("POST", self.issue_url, **self.headers), 401)
        self.refused(self.client.generic("POST", self.issue_url, **self.auth, data=b"{}"), 400)
        for method, url in (
            ("POST", self.issue_url + "?extra=1"),
            ("GET", self.issue_url),
            ("GET", self.archive + "?token=x"),
            ("POST", self.archive),
            ("GET", self.discovery + "&service=git-upload-pack"),
            ("GET", self.remote + "/info/refs"),
            ("GET", self.discovery.replace("upload", "receive")),
            ("POST", self.upload + "?x=1"),
            ("POST", self.remote + "/git-receive-pack"),
            ("GET", self.archive + "/"),
            ("GET", "/_actions/sources/9223372036854775808/archive"),
            ("POST", self.issue_url.replace(self.base, self.base.upper())),
        ):
            self.refused(self.client.generic(method, url, **self.headers), 404)
        self.refused(
            self.client.get(self.discovery, HTTP_GIT_PROTOCOL="version=3", **self.headers), 400
        )
        self.refused(
            self.client.post(self.upload, b"x", content_type="text/plain", **self.headers), 400
        )
        self.count(1)
        self.refused(
            self.client.generic("POST", self.issue_url.replace(self.base, self.head), **self.auth)
        )

    def test_both_sides_can_revoke_and_new_acceptance_never_revives_older_token(self):
        self.ready()
        newer = self.approved_source()["id"]
        second = self.issue()
        self.assertEqual(second["approval_id"], newer)
        second_url = f"/_actions/sources/{newer}/archive"
        self.refused(self.client.get(second_url, **self.headers), 401)
        self.assertEqual(self.client.get(self.archive, **self.headers).status_code, 200)
        self.write(f"{self.source_url}/{self.approval}/revoke", self.member)
        self.refused(self.client.get(self.archive, **self.headers))
        self.write(f"{self.consumer_url}/{newer}/revoke")
        self.approved_source()
        self.refused(self.client.get(second_url, HTTP_AUTHORIZATION="Bearer " + second["token"]))
        self.refused(self.client.get(self.archive, **self.headers))

    def test_same_owner_still_needs_both_decisions(self):
        self.create_source(self.owner)
        offer = self.offer_source()
        self.start()
        self.refused(self.client.generic("POST", self.issue_url, **self.auth))
        self.accept_source(offer["id"])
        self.assertEqual(self.issue()["approval_id"], offer["id"])

    def test_same_workflow_at_unapproved_commit(self):
        self.approved_source()
        self.commit_files({"other": "change"})
        self.start()
        self.refused(self.client.generic("POST", self.issue_url, **self.auth))

    def test_missing_contents_permission(self):
        self.commit_files({self.path: "permissions: {}\n" + WORKFLOW})
        self.policy = self.approve_req(self.path, version=1).json()
        self.pins.update(
            policy=str(self.policy["id"]),
            workflow_commit=self.policy["source_commit"],
            fingerprint=self.policy["approval_fingerprint"],
        )
        self.approved_source()
        self.start()
        self.assertEqual(self.parent.scopes["contents"], "none")
        self.refused(self.client.generic("POST", self.issue_url, **self.auth))

    def test_disable_revokes_parent_even_on_refusal(self):
        self.ready()
        self.write(f"{self.actions_url}/{self.policy['id']}/disable")
        self.refused(self.client.get(self.archive, **self.headers), 401)
        self.parent.refresh_from_db()
        self.assertIsNotNone(self.parent.revoked_at)

    def test_owner_loss(self):
        self.ready()
        self.member_user.is_active = False
        self.member_user.save(update_fields=["is_active"])
        self.refused(self.client.get(self.archive, **self.headers))

    def test_audiences(self):
        self.ready()
        RepositoryMode.objects.filter(repo_id=self.source_id).update(version=F("version") + 1)
        self.refused(self.client.get(self.archive, **self.headers))
        self.approved_source()
        Repository.objects.filter(pk=self.repo_row.pk).update(
            visibility_version=F("visibility_version") + 1
        )
        self.refused(self.client.generic("POST", self.issue_url, **self.auth), 401)

    def test_bad_mac_does_not_trigger_live_updates_and_lease_is_independent(self):
        self.ready()
        altered = self.secret[:-1] + ("0" if self.secret[-1] != "0" else "1")
        with patch.object(timezone, "now", return_value=self.parent.claim.lease_expires_at):
            self.refused(self.client.get(self.archive, HTTP_AUTHORIZATION="Bearer " + altered), 401)
            self.parent.refresh_from_db()
            self.assertIsNone(self.parent.revoked_at)
            self.refused(self.client.get(self.archive, **self.headers), 401)
            self.parent.refresh_from_db()
            self.assertEqual(self.parent.revoke_reason, "lease_expired")

    def test_token_expires_without_renewal(self):
        self.ready()
        expires = datetime.fromisoformat(self.issue()["expires_at"])
        with patch.object(timezone, "now", return_value=expires):
            self.refused(self.client.get(self.archive, **self.headers), 401)
        self.parent.refresh_from_db()
        self.assertIsNone(self.parent.revoked_at)

    def test_finished_job(self):
        self.ready()
        self.running.finish()
        self.refused(self.client.get(self.archive, **self.headers), 401)

    def test_absent_object_no_fallback(self):
        self.ready()
        git(self.work, "push", str(self.source_bare), f"{self.head}:refs/heads/main")
        (self.source_bare / "objects" / self.base[:2] / self.base[2:]).unlink()
        before = set(self.root.iterdir())
        self.refused(self.client.get(self.archive, **self.headers), 503)
        self.refused(self.client.get(self.discovery, **self.headers), 503)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_membership_loss_during_archive(self):
        self.ready()
        archive = source_snapshot.archive

        def remove_access(path, **kwargs):
            data = archive(path, **kwargs)
            Grant.objects.filter(repo=self.repo_row, user=self.member_user).delete()
            return data

        with patch.object(source_snapshot, "archive", remove_access):
            self.refused(self.client.get(self.archive, **self.headers))

    def test_cancel_during_git(self):
        self.ready()
        exchange = git_compat.upload_pack

        def cancel(*args, **kwargs):
            data = exchange(*args, **kwargs)
            self.write(f"{self.actions_url}/runs/{self.running.job.attempt.run_id}/cancel")
            return data

        with patch.object(git_compat, "upload_pack", cancel):
            self.refused(self.fetch(), 401)

    def test_revoke_during_body_read(self):
        self.ready()
        read = WSGIRequest.read

        def revoke(request, *args, **kwargs):
            data = read(request, *args, **kwargs)
            if request.path == self.upload:
                self.write(f"{self.source_url}/{self.approval}/revoke", self.member)
            return data

        with (
            patch.object(WSGIRequest, "read", revoke),
            patch.object(source_snapshot, "snapshot") as snapshot,
        ):
            self.refused(self.fetch())
            snapshot.assert_not_called()
        self.count(2)

    def test_rotation_short_parent_and_previously_issued_grant(self):
        self.ready()
        claim = self.parent.claim
        with patch.object(grants, "MAX_API_GRANT_TTL_SECONDS", 30):
            fresh = grants.issue_claim_grants(claim)
        self.refused(self.client.get(self.archive, **self.headers), 401)
        self.auth = {"HTTP_AUTHORIZATION": "Bearer " + fresh["api_token"]}
        result = self.issue()
        self.assertEqual(
            datetime.fromisoformat(result["expires_at"]),
            fresh["api_grant"].expires_at.replace(microsecond=0),
        )

    def test_superseded_policy_with_identical_fingerprint(self):
        self.ready()
        again = self.approve_req(self.path, version=1).json()
        self.assertEqual(again["approval_fingerprint"], self.policy["approval_fingerprint"])
        self.refused(self.client.get(self.discovery, **self.headers), 401)

    def test_run_trust_checked_even_with_accepted_agreement(self):
        self.ready()
        with patch.object(grants, "untrusted_run", return_value=True):
            self.refused(self.client.get(self.archive, **self.headers))
            self.refused(self.client.generic("POST", self.issue_url, **self.auth))


class ForkSourceGrantTests(ForkCase):
    def test_approved_fork_is_refused_before_consent_lookup(self):
        self.approve_ok(1, self.open_fork_pull())
        running = Running(self, next(self.scopes))
        self.assertEqual(running.job.plan["event_trust"], grants.UNTRUSTED_FORK)
        self.assertEqual(running.job.plan["permissions"]["contents"], "read")
        with patch("hosting.actions.source_approvals.matching_agreement") as lookup:
            response = self.client.generic(
                "POST",
                f"/_actions/sources/{self.source}/{self.commit}/grant",
                HTTP_AUTHORIZATION="Bearer " + running.github_token,
            )
            self.assertEqual(response.status_code, 403)
            lookup.assert_not_called()
