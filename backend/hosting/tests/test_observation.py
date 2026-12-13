import base64
import io
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.db import OperationalError, connection
from django.test import Client
from django.utils import timezone

from hosting import languages, merges, receives, transport
from hosting.errors import Limit
from hosting.git import GitFailure, GitTimeout
from hosting.git import git as server_git
from hosting.models import (
    Activity,
    Estimate,
    Issue,
    LanguageCount,
    LatestChange,
    MergeAttempt,
    PendingReceive,
    PublicationStart,
    Release,
    Repository,
    Token,
    Workflow,
)
from hosting.publication import Publication, locked

from .base import git
from .test_automation import AutomationCase
from .test_discovery import API, DiscoveryCase
from .test_publication import Stop
from .test_reviews import key


def refresh(*args):
    output = io.StringIO()
    call_command("refresh_discovery", *args, stdout=output, stderr=output)
    return output.getvalue()


class EstimateTests(DiscoveryCase):
    def row(self):
        return self.owner.get(API + "/library").json()["items"][0]

    def test_raw_paths_repeated_blobs_branch_choice_and_known_empty(self):
        self.assertEqual(self.row()["languages"], [])
        for name in (
            "one.PY",
            ".config.py",
            ".go",
            "two.PYi",
            "index.d.ts",
            "guide.CTS",
            "x.rs",
            "a.kt",
            "b.js",
        ):
            (self.work / name).write_text("same blob")
        (self.work / "a.kt").chmod(0o755)
        (self.work / "link.php").symlink_to("a.kt")
        (self.work / os.fsdecode(b"\xff.go")).touch()
        tip = self.push()
        git(self.bare, "update-ref", "refs/heads/a", tip)
        git(self.bare, "update-ref", "refs/tags/ignore", self.base)
        refresh("1")
        self.assertEqual(self.row()["languages"], [])
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        refresh("1")
        expected = [
            {"language": name, "files": files}
            for name, files in (
                ("python", 3),
                ("typescript", 2),
                ("go", 1),
                ("javascript", 1),
                ("kotlin", 1),
                ("rust", 1),
            )
        ]
        self.assertEqual(self.row()["languages"], expected)
        self.assertEqual(Estimate.objects.get().tip, tip)
        self.assertIsNone(self.row()["change"])
        git(self.bare, "update-ref", "-d", "refs/heads/a")
        git(self.bare, "update-ref", "-d", "refs/heads/fix/http")
        refresh("--all")
        self.assertEqual(self.row()["languages"], [])

    def test_file_and_byte_limits_discard_entire_result(self):
        repo = Repository.objects.get()
        blob = git(self.bare, "rev-parse", "main:notes.txt")

        def tree(number):
            entries = b"".join(f"100644 blob {blob}\t{i}\n".encode() for i in range(number))
            return server_git("mktree", body=entries, repo=repo).strip().decode()

        self.assertEqual(languages.scan(repo, tree(50_000)), {})
        with self.assertRaises(Limit):
            languages.scan(repo, tree(50_001))
        with patch.object(languages, "TREE_BYTES", 10):
            self.assertIn("1 incomplete", refresh("--all"))
        self.assertIsNone(self.row()["languages"])
        refresh("1")
        with patch.object(languages, "scan", side_effect=GitTimeout):
            self.assertIn("1 incomplete", refresh("1"))
        self.assertIsNone(self.row()["languages"])
        with patch.object(languages, "SECONDS", 0), self.assertRaises(CommandError):
            refresh("1")
        self.assertIsNone(self.row()["languages"])

    def test_failed_publication_refresh_cannot_reuse_private_counts(self):
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        (self.work / "index.py").touch()
        git(self.bare, "update-ref", "refs/heads/main", self.push())
        refresh("1")
        self.assertEqual(self.row()["languages"], [{"language": "python", "files": 1}])
        self.write(self.owner, self.url + "/issues", title="Before publication", body="")
        original = self.row()["change"]
        with (
            self.assertLogs("hosting.languages") as logs,
            patch.object(languages, "scan", side_effect=GitTimeout),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.publish()
        self.assertIn("refresh_discovery 1", logs.output[0])
        self.assertIsNone(self.row()["languages"])
        self.assertFalse(LanguageCount.objects.exists())
        self.assertEqual(self.owner.get(API + "/feed").json()["unknown_sources"], 1)
        refresh("1")
        self.assertEqual(self.owner.get(API + "/feed").json()["signals"], ["python"])
        self.assertEqual(self.row()["change"], original)
        fork = self.write(self.member, self.url + "/forks", name="copy").json()
        self.assertEqual(LanguageCount.objects.get(estimate_id=fork["id"]).files, 1)

    def test_visibility_race_while_scanning_and_all_continues_after_busy(self):
        repo = Repository.objects.get()
        scan = languages.scan

        def change(*args):
            counts = scan(*args)
            Repository.objects.update(visibility="public")
            return counts

        with patch.object(languages, "scan", change), self.assertRaises(CommandError):
            refresh("1")
        self.assertIsNone(self.row()["languages"])
        self.post(self.owner, API + "/repos", name="other")
        Estimate.objects.all().delete()
        with (
            locked(repo),
            patch("hosting.publication.LOCK_TIMEOUT", 0),
            self.assertRaises(CommandError),
        ):
            refresh("--all")
        self.assertEqual(Estimate.objects.get().repo_id, 2)

    def test_all_six_discussions_and_release_with_whole_second_ties(self):
        repo = Repository.objects.get()
        at = datetime(2026, 12, 12, 18, 19, 20, tzinfo=UTC)

        def check(kind):
            change = LatestChange.objects.get()
            self.assertEqual((change.kind, change.at), (kind, at))
            self.assertEqual(self.row()["change"]["at"], "2026-12-12T18:19:20Z")

        def release(ref):
            Release.objects.create(
                repo=repo,
                author=repo.owner,
                ref=ref,
                oid=self.base,
                commit=self.base,
                title=ref,
                notes="",
            )

        with patch.object(timezone, "now", return_value=at):
            release("v1")
            check("release")
            self.write(self.owner, self.url + "/issues", title="title", body="")
            check("issue")
            self.write(self.owner, self.url + "/issues/1/comments", body="test")
            check("issue_comment")
            self.create()
            check("pull")
            self.post(self.owner, self.detail + "/comments", **self.comment)
            check("comment")
            self.write(
                self.owner,
                self.detail + "/threads",
                **self.tips,
                body="see",
                line="2",
                path="notes.txt",
                side="new",
            )
            check("thread")
            self.write(self.owner, self.detail + "/threads/1/replies", body="ok")
            check("reply")
            release("v2")
            check("reply")
        self.assertEqual(Activity.objects.count(), 6)
        with connection.cursor() as cursor:
            cursor.execute("SELECT CAST(at AS TEXT) FROM hosting_latestchange")
            self.assertEqual(cursor.fetchone(), ("2026-12-12 18:19:20",))


class ReceiveTests(AutomationCase):
    def setUp(self):
        super().setUp()
        token = self.owner.defaults["HTTP_AUTHORIZATION"].split()[1]
        auth = base64.b64encode(("lab:" + token).encode()).decode()
        self.http = Client(HTTP_AUTHORIZATION="Basic " + auth)
        self.previous = LatestChange.objects.get().at
        refresh("1")

    def receive(self, ref=None):
        body = b"0000"
        if ref:
            command = f"{'0' * 40} {self.head} refs/tags/{ref}\0report-status\n".encode()
            body = (
                f"{len(command) + 4:04x}".encode()
                + command
                + body
                + server_git("pack-objects", "--stdout", repo=self.repo_row)
            )
        return self.http.post(
            "/git/lab/relay.git/git-receive-pack",
            body,
            content_type="application/x-git-receive-pack-request",
        )

    def pending(self):
        return PendingReceive.objects.create(
            repo=self.repo_row, baseline=receives.snapshot(self.repo_row)
        )

    def test_interrupted_push_recovery_uses_start_time_and_preserves_newer_issue(self):
        with patch.object(receives, "finish", side_effect=Stop), self.assertRaises(Stop):
            self.receive("actual")
        pending = PendingReceive.objects.get()
        self.assertEqual(git(self.bare, "rev-parse", "actual"), self.head)
        self.assertIsNone(self.owner.get(API + "/recent").json()["items"][0]["languages"])
        self.assertTrue(Estimate.objects.exists())
        for _ in range(2):
            refresh("1")
            row = LatestChange.objects.get()
            self.assertEqual((row.kind, row.at), ("push", pending.started))
        pending = self.pending()
        git(self.bare, "update-ref", "-d", "refs/tags/actual")
        issue = Issue.objects.create(
            repo=self.repo_row, number=1, title="later", author=self.repo_row.owner
        )
        refresh("1")
        self.assertEqual(LatestChange.objects.get().at, issue.created_at)

    def test_unknown_baseline_never_takes_second_snapshot(self):
        with (
            patch.object(receives, "snapshot", side_effect=[GitTimeout()]) as listing,
            self.assertLogs("hosting.receives"),
        ):
            self.assertEqual(self.receive("unknown").status_code, 200)
        self.assertEqual(listing.call_count, 1)
        self.assertFalse(PendingReceive.objects.exists())
        self.assertFalse(Estimate.objects.exists())
        self.assertEqual(git(self.bare, "rev-parse", "unknown"), self.head)
        PendingReceive.objects.create(repo=self.repo_row, baseline=None)
        with (
            patch.object(receives, "snapshot", side_effect=AssertionError),
            self.assertLogs("hosting.receives"),
        ):
            output = refresh("1", "--accept-gap")
            self.assertIn("push time is unknown", output)
            self.assertIn("1 refreshed", output)
        self.assertTrue(Estimate.objects.exists())
        self.assertEqual(LatestChange.objects.get().at, self.previous)
        self.assertFalse(PendingReceive.objects.exists())

    def test_final_timeout_blocks_writes_and_receipt_replay_until_accepted(self):
        request_id = key()
        attempt = self.submit("queue", request_id=request_id)
        workflow = dict(
            name="tests", version="0", request_id=key(), definition=json.dumps(self.definition)
        )
        result = self.write(self.flows, **workflow)
        with (
            patch.object(
                receives, "snapshot", side_effect=[receives.snapshot(self.repo_row), GitTimeout()]
            ),
            self.assertLogs("hosting.receives"),
        ):
            response = self.receive("timeout")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"ok refs/tags/timeout", response.content)
        self.assertTrue(PendingReceive.objects.exists())
        with (
            patch.object(receives, "snapshot", side_effect=GitTimeout),
            self.assertLogs("hosting.receives"),
        ):
            for command in ("process_merge_queue", "reconcile_merges"):
                with self.assertRaisesMessage(
                    CommandError, "manage.py refresh_discovery 1"
                ) as error:
                    self.operate(command)
                self.assertIn("--accept-gap loses the push time", str(error.exception))
            self.error(self.receive("blocked"), 503, "service_unavailable")
            self.error(
                self.post(
                    self.owner,
                    self.detail + "/queue",
                    method="merge",
                    request_id=request_id,
                    **self.pin,
                ),
                503,
                "service_unavailable",
            )
            self.error(self.post(self.owner, self.flows, **workflow), 503, "service_unavailable")
            with self.assertRaises(CommandError):
                refresh("1")
            self.assertEqual(MergeAttempt.objects.get().status, "waiting")
            self.assertTrue(PendingReceive.objects.exists())
            self.assertIn("push time is unknown", refresh("1", "--accept-gap"))
        self.assertFalse(Estimate.objects.exists())
        self.assertFalse(PendingReceive.objects.exists())
        self.assertEqual(self.submit("queue", request_id=request_id), attempt)
        self.assertEqual(self.write(self.flows, **workflow), result)
        self.assertEqual(Workflow.objects.count(), 1)
        self.assertIn("1 refreshed", refresh("1", "--accept-gap"))
        self.assertEqual(LatestChange.objects.get().at, self.previous)
        self.assertEqual(self.receive("after").status_code, 200)
        self.assertEqual(LatestChange.objects.get().kind, "push")
        self.operate()
        self.assertEqual(MergeAttempt.objects.get().status, "merged")

    def test_accept_gap_limits_and_failed_sql_repair(self):
        for args in ((), ("--all", "--accept-gap"), ("1", "--all"), ("--accept-gap",), ("0",)):
            with self.subTest(args=args), self.assertRaises(CommandError):
                refresh(*args)
        pending = self.pending()
        git(self.bare, "update-ref", "refs/tags/actual", self.head)
        with (
            locked(self.repo_row),
            patch("hosting.publication.LOCK_TIMEOUT", 0),
            self.assertRaises(CommandError),
        ):
            refresh("1", "--accept-gap")
        with self.assertLogs("hosting.receives"):
            with patch.object(receives, "snapshot", side_effect=GitFailure(128)):
                with self.assertRaises(CommandError):
                    refresh("1", "--accept-gap")
                for command in ("process_merge_queue", "reconcile_merges"):
                    with self.assertRaisesMessage(CommandError, "refresh_discovery 1") as error:
                        self.operate(command)
                    self.assertNotIn("--accept-gap", str(error.exception))
            with (
                patch.object(PendingReceive, "delete", side_effect=OperationalError),
                self.assertRaises(CommandError),
            ):
                refresh("1", "--accept-gap")
        self.assertTrue(PendingReceive.objects.exists())
        self.assertTrue(Estimate.objects.exists())
        self.assertEqual(LatestChange.objects.get().at, self.previous)
        refresh("1", "--accept-gap")
        self.assertEqual(LatestChange.objects.get().at, pending.started)

    def test_unchanged_receive_restores_counts_and_overflow_finishes_as_gap(self):
        original = transport.git
        estimate = Estimate.objects.get()

        def send(*args, **kwargs):
            self.assertIsNone(self.owner.get(API + "/recent").json()["items"][0]["languages"])
            return original(*args, **kwargs)

        with (
            patch.object(transport, "git", send),
            patch.object(languages, "scan", side_effect=AssertionError),
        ):
            self.assertEqual(self.receive().status_code, 200)
        self.assertEqual(Estimate.objects.get().tip, estimate.tip)
        self.assertEqual(self.owner.get(API + "/recent").json()["items"][0]["languages"], [])
        self.pending()
        with patch.object(receives, "GIT_LIMIT", 10), self.assertLogs("hosting.receives"):
            output = refresh("1", "--accept-gap")
            self.assertIn("push time is unknown", output)
            self.assertIn("1 refreshed", output)
        self.assertFalse(PendingReceive.objects.exists())
        self.assertEqual(LatestChange.objects.get().at, self.previous)

    def test_revoked_authority_and_failed_intent_prevent_writer(self):
        with (
            patch.object(PendingReceive, "save", side_effect=OperationalError),
            patch.object(transport, "git", side_effect=AssertionError),
        ):
            self.error(self.receive(), 503, "service_unavailable")

        def revoke(repo):
            baseline = receives.snapshot(repo)
            Token.objects.all().delete()
            return baseline

        with (
            patch.object(receives, "baseline", revoke),
            patch.object(transport, "git", side_effect=AssertionError),
        ):
            self.error(self.receive(), 401, "invalid_credentials")
        self.assertFalse(PendingReceive.objects.exists())

    def test_transport_error_after_git_committed_still_observes_change(self):
        original = transport.git

        def lose_reply(*args, **kwargs):
            original(*args, **kwargs)
            raise GitFailure(1)

        with patch.object(transport, "git", lose_reply):
            self.error(self.receive("lost"), 503, "service_unavailable")
        self.assertFalse(PendingReceive.objects.exists())
        self.assertEqual(LatestChange.objects.get().kind, "push")

    def test_surviving_writer_holds_lock_after_supervisor_kills_group(self):
        survivor = None
        launch = subprocess.Popen

        def start(command, **options):
            nonlocal survivor
            if options["env"].get("PATH_INFO", "").endswith("git-receive-pack"):
                survivor = launch(
                    ["git", "receive-pack", "--stateless-rpc", str(self.bare)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={
                        "PATH": os.defpath,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": os.devnull,
                    },
                    pass_fds=options["pass_fds"],
                    start_new_session=True,
                )
                options["stdin"] = subprocess.PIPE
            return launch(command, **options)

        try:
            with (
                patch("hosting.git.subprocess.Popen", start),
                patch.object(transport, "HTTP_TIMEOUT", 0.1),
                self.assertLogs("hosting.receives"),
                patch.object(receives, "snapshot", wraps=receives.snapshot) as listing,
            ):
                self.error(self.receive(), 503, "service_unavailable")
                self.assertIsNone(survivor.poll())
                self.assertEqual(listing.call_count, 1)
                self.assertTrue(PendingReceive.objects.exists())
                with patch("hosting.publication.LOCK_TIMEOUT", 0), self.assertRaises(CommandError):
                    refresh("1", "--accept-gap")
        finally:
            if survivor:
                survivor.kill()
                survivor.communicate(timeout=5)
        refresh("1")
        self.assertFalse(PendingReceive.objects.exists())
        self.assertEqual(LatestChange.objects.get().at, self.previous)

    def test_failed_publication_restores_estimate_and_accept_gap_cannot_resolve_it(self):
        with patch.object(Publication, "publish", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        self.assertIsNone(self.owner.get(API + "/recent").json()["items"][0]["languages"])
        with self.assertRaises(CommandError):
            refresh("1", "--accept-gap")
        self.assertEqual(MergeAttempt.objects.get().status, "publishing")
        self.operate("reconcile_merges")
        self.assertEqual(MergeAttempt.objects.get().status, "failed")
        self.assertEqual(self.owner.get(API + "/recent").json()["items"][0]["languages"], [])
        self.assertFalse(PublicationStart.objects.exists())

    def test_queue_time_and_late_verification_do_not_change_publication_time(self):
        self.submit("queue")
        publication = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=10)
        with (
            patch.object(timezone, "now", return_value=publication),
            patch.object(merges, "resolve", side_effect=Stop),
            self.assertRaises(Stop),
        ):
            self.operate()
        self.assertEqual(PublicationStart.objects.get().started, publication)
        with patch.object(timezone, "now", return_value=publication + timedelta(seconds=20)):
            self.operate("reconcile_merges")
        change = LatestChange.objects.get()
        self.assertEqual((change.kind, change.at), ("merge", publication))
        self.assertFalse(PublicationStart.objects.exists())
        self.assertEqual(Estimate.objects.get().tip, git(self.bare, "rev-parse", "main"))
        with connection.cursor() as cursor:
            cursor.execute("SELECT CAST(at AS TEXT) FROM hosting_latestchange")
            self.assertEqual(cursor.fetchone(), (publication.strftime("%Y-%m-%d %H:%M:%S"),))

    def test_delayed_merge_never_displaces_newer_discussion(self):
        with patch.object(merges, "resolve", side_effect=Stop), self.assertRaises(Stop):
            self.submit()
        later = Issue.objects.create(
            repo=self.repo_row, number=1, title="later", author=self.repo_row.owner
        )
        self.operate("reconcile_merges")
        self.assertEqual(LatestChange.objects.get().at, later.created_at)
