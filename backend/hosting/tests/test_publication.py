import os
import selectors
import subprocess
from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.management import CommandError
from django.db import connection
from django.test import Client
from django.utils import timezone

from hosting import merges
from hosting.access import digest
from hosting.models import Audit, MergeAttempt, Receipt, Repository, Token
from hosting.publication import Publication, locked

from .base import client_for, git
from .test_landing import LandingCase
from .test_reviews import key


class Stop(BaseException):
    pass


class RecoveryTests(LandingCase):
    def test_abandoned_direct_and_queued_interruption(self):
        request_id = key()
        with patch.object(Publication, "prepare", side_effect=Stop), self.assertRaises(Stop):
            self.submit(request_id=request_id)
        self.assertEqual(self.review()["attempt"]["status"], "waiting")
        self.assertEqual(MergeAttempt.objects.get().status, "waiting")
        self.write(self.policy_url, **self.rule)
        self.assertEqual(self.show(self.submit(request_id=request_id))["status"], "failed")
        self.check()
        self.decide()
        pk = self.submit("queue")
        with patch.object(Publication, "prepare", side_effect=Stop), self.assertRaises(Stop):
            self.operate()
        self.assertEqual(self.show(pk)["status"], "waiting")
        self.operate()
        self.assertTrue(self.show(pk)["result"]["verified"])

    def test_close_after_interrupted_publication_observes_merged_state(self):
        with patch.object(merges, "resolve", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        request_id = key()
        result = self.post(
            self.owner,
            self.detail + "/state",
            state="closed",
            generation="1",
            request_id=request_id,
        )
        self.error(result, 409, "state_changed")
        self.assertEqual(self.review()["state"], "merged")
        self.assertFalse(Receipt.objects.filter(request_id=request_id).exists())

    def test_before_git_then_after_git_credential_revoked(self):
        with patch.object(Publication, "publish", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        self.assertEqual(self.show(1)["status"], "publishing")
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.base)
        self.operate()
        self.assertEqual(self.show(1)["status"], "failed")
        with patch.object(merges, "resolve", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        attempt = MergeAttempt.objects.get(pk=2)
        self.assertEqual(attempt.status, "publishing")
        self.assertEqual(git(self.bare, "rev-parse", "main"), attempt.candidate_oid)
        Token.objects.filter(pk=attempt.token_id).delete()
        self.owner = client_for("lab")
        self.operate("reconcile_merges")
        self.operate("reconcile_merges")
        self.assertTrue(self.show(2)["result"]["verified"])
        self.assertEqual(Audit.objects.filter(action="Merge pull request").count(), 1)

    def test_sql_rollback_then_split_evidence_blocks_every_writer(self):
        request_id = key()
        with patch.object(merges, "log", side_effect=Stop), self.assertRaises(Stop):
            self.submit(request_id=request_id)
        self.assertEqual(self.review()["state"], "open")
        self.assertEqual(self.show(1)["status"], "publishing")
        source = "refs/git-platform/merges/1/source"
        git(self.bare, "update-ref", "-d", source)
        self.assertEqual(self.submit(request_id=request_id), 1)
        self.assertEqual(self.show(1)["status"], "recovery_required")
        self.assertEqual(self.review()["blockers"][0], "recovery_required")
        for path, client, data in (
            (self.policy_url, self.owner, self.rule),
            (self.detail + "/state", self.owner, dict(generation="1", state="closed")),
            (self.detail + "/decisions", self.member, dict(self.pin, decision="approve", body="")),
            (self.detail + "/checks", self.owner, dict(self.pin, name="tests", status="success")),
            (self.detail + "/queue", self.member, dict(self.pin, method="merge")),
            (self.detail + "/merge", self.owner, dict(self.pin, method="merge")),
            (self.attempts + "/1/cancel", self.owner, {}),
        ):
            self.error(self.post(client, path, request_id=key(), **data), 503, "recovery_required")
        with self.assertRaises(CommandError):
            self.operate("reconcile_merges")
        git(self.bare, "update-ref", source, self.head)
        with self.assertRaises(CommandError):
            self.operate()
        self.assertIn("attempt 1: merged", self.operate("reconcile_merges"))
        self.assertTrue(self.show(1)["result"]["verified"])

    def test_kill_real_prepared_writer_and_recover_only_after_offline_cleanup(self):
        with patch.object(Publication, "publish", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        attempt = MergeAttempt.objects.get()
        popen = subprocess.Popen
        process = None

        def interrupt(command, **options):
            nonlocal process
            stream = options.pop("stdin")
            body = stream.read().removesuffix(b"commit\0")
            process = popen(command, stdin=subprocess.PIPE, **options)
            process.stdin.write(body)
            process.stdin.flush()
            # Simulate loss of the caller after the supervisor started Git.
            raise Stop

        try:
            with (
                locked(self.repo_row) as work,
                patch("hosting.git.subprocess.Popen", interrupt),
                self.assertRaises(Stop),
            ):
                work.publish(attempt)
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                output = b""
                for _ in range(2):
                    self.assertTrue(selector.select(timeout=3))
                    output += os.read(process.stdout.fileno(), 1024)
                    if b"prepare: ok" in output:
                        break
                self.assertIn(b"prepare: ok", output)
            with patch("hosting.publication.LOCK_TIMEOUT", 0.05):
                with self.assertRaisesMessage(CommandError, "writer lock is busy"):
                    self.operate("reconcile_merges")
                self.error(
                    self.post(self.owner, self.policy_url, request_id=key(), **self.rule),
                    503,
                    "service_unavailable",
                )
        finally:
            if process is not None:
                process.kill()
                process.communicate(timeout=5)
        locks = list(self.bare.rglob("*.lock"))
        self.assertIn(self.bare / "HEAD.lock", locks)
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.base)
        with self.assertRaises(CommandError):
            self.operate()
        self.assertEqual(self.show(1)["status"], "recovery_required")
        for path in locks:
            self.assertTrue(path.is_file())
            path.unlink()
        packed = self.bare / "packed-refs.lock"
        packed.touch()
        with self.assertRaises(CommandError):
            self.operate("reconcile_merges")
        packed.unlink()
        self.assertIn("attempt 1: failed", self.operate("reconcile_merges"))
        self.assertEqual(self.show(1)["status"], "failed")

    def test_policy_change_and_vote_revocation_while_queued(self):
        pk = self.submit("queue")
        self.write(self.policy_url, **self.rule)
        self.operate()
        self.assertEqual(self.show(pk)["status"], "blocked")
        self.check()
        self.decide()
        pk = self.submit("queue")
        self.decide("request_changes")
        self.operate()
        self.assertEqual(self.show(pk)["status"], "blocked")
        self.decide()
        pk = self.submit("queue")
        self.write(self.attempts + f"/{pk}/cancel", self.member)
        self.error(
            self.post(self.owner, self.attempts + f"/{pk}/cancel", request_id=key()),
            409,
            "attempt_finished",
        )

    def test_revocation_before_intent_and_admitted_after_revocation(self):
        prepare = Publication.prepare

        def revoke(work, attempt, revision):
            prepare(work, attempt, revision)
            Token.objects.filter(pk=attempt.token_id).delete()

        with patch.object(Publication, "prepare", revoke):
            pk = self.submit()
        self.owner = client_for("lab")
        self.assertEqual(self.show(pk)["status"], "blocked")
        self.assertEqual(git(self.bare, "rev-parse", "main"), self.base)
        publish = Publication.publish

        def admitted(work, attempt):
            Token.objects.filter(pk=attempt.token_id).delete()
            publish(work, attempt)

        with patch.object(Publication, "publish", admitted):
            pk = self.submit()
        self.owner = client_for("lab")
        self.assertEqual(self.show(pk)["status"], "merged")

    def test_browser_authorization_requires_original_valid_session(self):
        user = User.objects.get(username="lab")
        for cause in ("expiry", "rotation", "logout", "password", "valid"):
            with self.subTest(cause=cause):
                browser = Client(HTTP_HOST="127.0.0.1:8000")
                browser.force_login(user)
                session = browser.session
                raw = session.session_key
                pk = self.submit("queue", client=browser)
                row = MergeAttempt.objects.get(pk=pk)
                self.assertEqual(row.session_digest, digest(raw))
                self.assertIsNone(row.token_id)
                session.save()
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT session_key FROM django_session WHERE merge_session_digest=%s",
                        [row.session_digest],
                    )
                    self.assertEqual(cursor.fetchone(), (raw,))
                if cause == "expiry":
                    Session.objects.filter(pk=raw).update(expire_date=timezone.now())
                elif cause == "rotation":
                    session.cycle_key()
                elif cause == "logout":
                    browser.logout()
                elif cause == "password":
                    user.set_password("changed")
                    user.save()
                    self.assertTrue(Session.objects.filter(pk=raw).exists())
                self.operate()
                self.assertEqual(
                    self.show(pk)["status"], "merged" if cause == "valid" else "blocked"
                )

    def test_summary_and_evidence_discard_visibility_interval(self):
        self.submit()

        def visibility(value):
            Repository.objects.filter(pk=self.repo_row.pk).update(visibility=value)

        evidence = Publication.evidence

        def interval(work, attempt):
            visibility("private")
            result = evidence(work, attempt)
            visibility("public")
            return result

        visibility("public")
        for url in (self.detail + "/review", self.attempts + "/1"):
            with patch.object(Publication, "evidence", interval):
                self.error(self.client.get(url), 503, "service_unavailable")
            with patch.object(
                Publication, "evidence", side_effect=lambda attempt: visibility("private")
            ):
                self.error(self.client.get(url), 401, "auth_required")
            visibility("public")

    def test_expired_readback_deadline_allows_fresh_verification_without_republication(self):
        publish = Publication.publish

        def timeout(work, attempt):
            publish(work, attempt)
            work.deadline = 0

        with patch.object(Publication, "publish", timeout):
            pk = self.submit()
        self.assertEqual(self.show(pk)["status"], "publishing")
        candidate = git(self.bare, "rev-parse", "main")
        with patch.object(Publication, "publish", side_effect=AssertionError):
            self.write(self.policy_url, **self.rule)
        self.assertTrue(self.show(pk)["result"]["verified"])
        self.assertEqual(self.review()["state"], "merged")
        self.assertEqual(git(self.bare, "rev-parse", "main"), candidate)

    def test_unreadable_target_preserves_verified_merge_evidence(self):
        attempt = self.submit()
        (self.bare / "refs/heads/main").write_text("invalid ref\n")
        proof = self.show(attempt)["result"]
        self.assertTrue(proof["verified"])
        self.assertIsNone(proof["reachable"])

    def test_unreadable_evidence_never_proves_absence(self):
        with patch.object(Publication, "publish", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        ref = self.bare / "refs/git-platform/merges/1/result"
        ref.parent.mkdir(parents=True)
        ref.write_text("invalid ref\n")
        with self.assertRaises(CommandError):
            self.operate("reconcile_merges")
        self.assertEqual(self.show(1)["status"], "recovery_required")
        ref.unlink()
        self.operate("reconcile_merges")
        self.assertEqual(self.show(1)["status"], "failed")

    def test_authorization_and_identity_precede_replay(self):
        pk = self.submit("queue", client=self.member)
        token_id = MergeAttempt.objects.get(pk=pk).token_id
        Token.objects.filter(pk=token_id).delete()
        self.member = client_for("alex")
        self.operate()
        self.assertEqual(self.show(pk)["status"], "blocked")
        request_id = key()
        self.submit("queue", client=self.member, request_id=request_id)
        self.error(
            self.post(
                self.member,
                self.detail + "/merge",
                **self.pin,
                method="merge",
                request_id=request_id,
            ),
            409,
            "request_id_conflict",
        )
        self.pull.repo.grant_set.filter(user__username="alex").update(role="reader")
        self.error(
            self.post(
                self.member,
                self.detail + "/queue",
                **self.pin,
                method="merge",
                request_id=request_id,
            ),
            403,
            "forbidden",
        )
        self.operate()
        self.assertEqual(self.show(2)["status"], "blocked")
