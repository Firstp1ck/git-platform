from unittest.mock import patch

from django.core.management import call_command

from hosting.browse import refs
from hosting.collaboration import submission
from hosting.models import Reply, ReviewThread

from .base import git
from .test_reviews import ReviewCase, key


class ThreadTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.create()
        self.url_threads = self.detail + "/threads"
        self.draft = {
            **self.tips,
            "body": "After which step?",
            "path": "notes.txt",
            "side": "new",
            "line": "2",
        }

    def start(self, client=None, **changes):
        return self.post(
            client or self.member,
            self.url_threads,
            **{**self.draft, "request_id": key(), **changes},
        )

    def test_context_deletion_addition_and_historical_replies(self):
        old = self.start(side="old").json()
        self.assertEqual(old["excerpt"], "before")
        self.assertEqual(old["side"], "old")
        self.assertEqual(self.start(line="1").json()["excerpt"], "first")
        self.assertEqual(self.start(side="old", line="3").json()["excerpt"], "last")
        attempt = key()
        root = self.start(request_id=attempt).json()
        self.assertEqual(
            root,
            {
                **self.draft,
                "line": 2,
                "merge_base_oid": self.base,
                "id": 4,
                "excerpt": "after",
                "author": "alex",
                "state": "open",
                "created_at": root["created_at"],
                "replies": [],
            },
        )
        self.file.write_text("moved")
        self.push()
        self.error(self.start(path="absent"), 409, "revision_changed")
        self.error(self.start(request_id=attempt, side="old"), 409, "request_id_conflict")
        git(self.bare, "branch", "-D", "fix/http")
        self.error(self.start(), 409, "comparison_unavailable")
        url = self.url_threads + "/4"
        state = url + "/state"
        resolve = {"state": "resolved", "request_id": key()}
        self.assertEqual(self.post(self.member, state, **resolve).json(), {"ok": True})
        payload = {"body": "After retry.", "request_id": key()}
        reply = self.post(self.owner, url + "/replies", **payload).json()
        self.assertEqual(
            reply,
            {"id": 1, "body": "After retry.", "author": "lab", "created_at": reply["created_at"]},
        )
        self.assertEqual(self.post(self.owner, url + "/replies", **payload).json(), reply)
        self.assertEqual(self.start(request_id=attempt).json(), root)
        rows = self.owner.get(self.url_threads).json()["items"]
        self.assertEqual(rows[0], old)
        self.assertEqual(rows[-1], dict(root, state="resolved", replies=[reply]))
        self.assertEqual(
            self.post(self.owner, state, state="open", request_id=key()).status_code, 200
        )
        self.assertEqual(self.post(self.member, state, **resolve).json(), {"ok": True})
        self.assertEqual(self.member.get(self.url_threads).json()["items"][-1]["state"], "open")
        call_command("revoke", "lab/relay", "alex")
        self.error(self.start(request_id=attempt), 404, "repository_not_found")
        self.error(self.member.get(self.url_threads), 404, "repository_not_found")
        self.error(self.post(self.member, state, **resolve), 404, "repository_not_found")

    def test_authorization_and_pull_scope(self):
        self.assertEqual(self.start(self.owner).status_code, 200)
        url = self.url_threads + "/1"
        state = url + "/state"
        payload = {"state": "resolved", "request_id": key()}
        self.error(self.post(self.member, state, **payload), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "writer")
        self.assertEqual(self.post(self.member, state, **payload).status_code, 200)
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.post(self.member, state, **payload), 403, "forbidden")
        self.request["request_id"] = key()
        self.create()
        other = self.pulls + "/2/threads/1"
        self.error(
            self.post(self.owner, other + "/replies", body="text", request_id=key()),
            404,
            "not_found",
        )
        self.error(self.post(self.owner, other + "/state", **payload), 404, "not_found")
        self.error(
            self.post(self.member, url + "/replies", body="  ", request_id=key()),
            400,
            "invalid_input",
        )
        self.error(
            self.post(self.owner, state, state="closed", request_id=key()), 400, "invalid_input"
        )

    def test_revocation_during_request_parsing_denies_saved_thread(self):
        attempt = key()
        self.assertEqual(self.start(request_id=attempt).status_code, 200)

        def revoke(*args):
            parsed = submission(*args)
            call_command("revoke", "lab/relay", "alex")
            return parsed

        with patch("hosting.threads.submission", revoke):
            self.error(self.start(request_id=attempt), 404, "repository_not_found")

    def test_retry_committed_during_git_validation_and_revocation(self):
        attempt = key()
        saved = []

        def move(*args):
            with patch("hosting.reviews.refs", refs):
                saved.append(self.start(request_id=attempt).json())
            self.file.write_text("another tip")
            self.push()
            return refs(*args)

        with patch("hosting.reviews.refs", move):
            retry = self.start(request_id=attempt)
        self.assertEqual(retry.json(), saved[0])
        self.assertEqual(self.owner.get(self.url_threads).json(), {"items": saved})
        git(self.bare, "update-ref", "refs/heads/fix/http", self.head)

        def revoke(*args):
            call_command("revoke", "lab/relay", "alex")
            return refs(*args)

        with patch("hosting.reviews.refs", revoke):
            self.error(self.start(), 404, "repository_not_found")
        self.assertEqual(self.owner.get(self.url_threads).json(), {"items": saved})

    def test_reject_invalid_lines_and_nontext(self):
        for change in (
            {"line": "0"},
            {"line": "1" * 19},
            {"line": "01"},
            {"line": "4"},
            {"line": 2},
            {"side": "both"},
            {"base_oid": "HEAD"},
            {"body": "  "},
            {"body": "x" * 4001},
        ):
            self.error(self.start(**change), 400, "invalid_input")
        self.error(self.start(path="absent"), 404, "path_not_found")
        self.file.write_bytes(b"first\r\n\n+++extra")
        (self.work / "image").write_bytes(b"\0binary")
        (self.work / "invalid").write_bytes(b"\xff")
        (self.work / "link").symlink_to("notes.txt")
        (self.work / "empty").touch()
        (self.work / "long").write_text("😄" * 1000 + "\n" + "😄" * 1001 + "\n")
        path = "/".join(["é" * 100] * 5 + ["x" * 20])
        target = self.work / path
        target.parent.mkdir(parents=True)
        target.write_text("content")
        self.draft["head_oid"] = self.push()
        for name in ("image", "invalid", "link", "empty"):
            self.error(self.start(path=name, line="1"), 400, "invalid_input")
        self.assertEqual(self.start(line="1").json()["excerpt"], "first\r")
        self.assertEqual(self.start().json()["excerpt"], "")
        self.assertEqual(self.start(line="3").json()["excerpt"], "+++extra")
        self.error(self.start(line="4"), 400, "invalid_input")
        self.error(self.start(path=path, line="1"), 413, "limit_exceeded")
        self.error(self.start(path="long"), 413, "limit_exceeded")
        self.assertEqual(self.start(path="long", line="1").json()["excerpt"], "😄" * 1000)
        self.error(self.start(path="long", line="1", side="old"), 400, "invalid_input")

    def test_multiple_hunks_and_divergent_tips(self):
        git(self.work, "switch", "main")
        rows = [str(n) for n in range(1, 31)]
        self.file.write_text("\n".join(rows))
        ancestor = self.push()
        git(self.work, "switch", "-c", "topic")
        rows[0:1] = ["-removed", "new"]
        rows[-1] = "end"
        self.file.write_text("\n".join(rows))
        head = self.push()
        git(self.work, "switch", "main")
        (self.work / "unrelated").touch()
        base = self.push()
        self.request.update(request_id=key(), head="topic")
        self.create()
        self.url_threads = self.pulls + "/2/threads"
        self.draft.update(base_oid=base, head_oid=head)
        self.error(self.start(line="15"), 400, "invalid_input")
        self.assertEqual(self.start(line="30", side="old").json()["excerpt"], "30")
        last = self.start(line="31").json()
        self.assertEqual(last["excerpt"], "end")
        self.assertEqual(last["merge_base_oid"], ancestor)
        self.error(self.start(line="32"), 400, "invalid_input")

    def test_shared_thread_budget_and_separate_general_comments(self):
        attempt = key()
        root = self.start(request_id=attempt).json()
        thread = ReviewThread.objects.get()
        Reply.objects.bulk_create(
            [Reply(author=thread.author, thread=thread, body="😄" * 4000) for _ in range(98)]
        )
        url = self.url_threads + "/1/replies"
        reply = {"body": "final", "request_id": key()}
        self.assertEqual(self.post(self.owner, url, **reply).status_code, 200)
        self.error(self.start(), 413, "limit_exceeded")
        self.error(
            self.post(self.owner, url, body="extra", request_id=key()), 413, "limit_exceeded"
        )
        self.assertEqual(self.start(request_id=attempt).json(), root)
        self.assertEqual(self.post(self.owner, url, **reply).status_code, 200)
        self.assertEqual(
            self.post(self.member, self.detail + "/comments", **self.comment).status_code, 200
        )
        response = self.owner.get(self.url_threads)
        self.assertLess(len(response.content), 8 * 1024**2)
        self.assertEqual(len(response.json()["items"][0]["replies"]), 99)
