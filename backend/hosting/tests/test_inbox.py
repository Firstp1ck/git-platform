from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import OperationalError

from hosting.models import Issue, Notice, Pull, Receipt

from .base import client_for
from .test_reviews import ReviewCase, key

NOTICES = "/api/v1/notifications"
INBOX = NOTICES + "?state=inbox"
DONE = NOTICES + "?state=done"


class InboxTests(ReviewCase):
    def setUp(self):
        super().setUp()
        call_command("grant", "lab/relay", "alex", "writer")
        User.objects.create_user("river")
        call_command("grant", "lab/relay", "river", "reader")
        self.reader = client_for("river")

    def test_delivery_deduplication_and_replay_for_all_events(self):
        for _ in range(2):
            self.assertEqual(self.post(self.member, self.pulls, **self.request).json()["number"], 1)
            self.assertEqual(
                self.post(self.reader, self.detail + "/comments", **self.comment).json()["author"],
                "river",
            )
        threads = self.detail + "/threads"
        root = dict(
            self.tips, body="Check this", line="2", side="new", path="notes.txt", request_id=key()
        )
        self.assertEqual(self.post(self.reader, threads, **root).json()["id"], 1)
        self.assertEqual(self.reader.get(INBOX).json(), {"items": [], "next": None})
        self.assertEqual(
            self.post(
                self.owner, threads + "/1/replies", body="thanks", request_id=key()
            ).status_code,
            200,
        )
        issue = self.post(
            self.member, self.url + "/issues", title="Bug", body="", request_id=key()
        ).json()
        self.assertEqual(issue["number"], 1)
        self.assertEqual(
            self.post(
                self.reader, self.url + "/issues/1/comments", body="same", request_id=key()
            ).status_code,
            200,
        )
        self.post(self.member, self.url + "/issues/1/state", state="closed", request_id=key())
        self.post(self.member, threads + "/1/state", state="resolved", request_id=key())

        def kinds(client):
            rows = client.get(INBOX).json()["items"]
            return [row["kind"] for row in rows]

        self.assertEqual(kinds(self.owner), ["issue_comment", "issue", "thread", "comment", "pull"])
        self.assertEqual(kinds(self.member), ["issue_comment", "reply", "thread", "comment"])
        self.assertEqual(kinds(self.reader), ["reply"])
        reply = self.reader.get(INBOX).json()["items"][0]
        self.assertEqual(
            reply,
            {
                "id": reply["id"],
                "repo_id": self.repo["id"],
                "owner": "lab",
                "repo": "relay",
                "kind": "reply",
                "number": 1,
                "title": "Update notes",
                "thread_id": 1,
                "actor": "lab",
                "created_at": reply["created_at"],
                "state": "inbox",
            },
        )
        self.assertTrue(reply["created_at"].endswith("Z"))
        row = self.owner.get(INBOX).json()["items"][1]
        self.assertIsNone(row["thread_id"])
        self.assertEqual(row["created_at"], issue["created_at"])
        self.assertEqual(row["title"], "Bug")
        self.assertEqual(row["actor"], "alex")
        call_command("revoke", "lab/relay", "river")
        call_command("revoke", "lab/relay", "alex")
        self.assertEqual(
            self.post(
                self.owner, threads + "/1/replies", body="later", request_id=key()
            ).status_code,
            200,
        )
        self.assertEqual(
            self.post(self.owner, self.detail + "/comments", **self.comment).status_code, 200
        )
        self.assertEqual(
            self.post(
                self.owner, self.url + "/issues/1/comments", body="later", request_id=key()
            ).status_code,
            200,
        )
        self.assertEqual(Notice.objects.count(), 10)

    def test_recipient_only_and_replay_after_restoration_and_revocation(self):
        self.create()
        self.post(self.owner, self.url + "/issues", title="Owner", body="", request_id=key())
        self.post(self.member, self.url + "/issues", title="Reader", body="", request_id=key())
        self.post(self.owner, self.url + "/issues/2/comments", body="Ack", request_id=key())
        notice = self.member.get(INBOX).json()["items"][0]
        url = f"{NOTICES}/{notice['id']}/state"
        change = {"request_id": key(), "state": "done"}
        self.error(self.post(self.owner, url, **change), 404, "not_found")
        self.error(self.post(self.member, NOTICES + "/999/state", **change), 404, "not_found")
        self.error(
            self.post(self.member, url, state="closed", request_id=key()), 400, "invalid_input"
        )
        self.assertEqual(self.post(self.member, url, **change).json(), {"ok": True})
        self.error(
            self.post(self.member, url, **dict(change, state="inbox")), 409, "request_id_conflict"
        )
        self.assertEqual(self.member.get(INBOX).json(), {"items": [], "next": None})
        self.assertEqual(
            self.member.get(DONE).json(), {"items": [dict(notice, state="done")], "next": None}
        )
        self.post(self.owner, self.url + "/issues/2/comments", body="Another", request_id=key())
        self.assertEqual(len(self.member.get(DONE).json()["items"]), 1)
        self.assertEqual(
            self.post(self.member, url, request_id=key(), state="inbox").status_code, 200
        )
        self.assertEqual(self.post(self.member, url, **change).json(), {"ok": True})
        self.assertEqual(self.member.get(INBOX).json()["items"][1], notice)
        call_command("revoke", "lab/relay", "alex")
        self.assertEqual(self.member.get(INBOX).json(), {"items": [], "next": None})
        self.error(self.post(self.member, url, **change), 404, "not_found")

    def test_page_after_recipient_and_access_filter(self):
        for i in range(51):
            self.post(self.member, self.url + "/issues", title=str(i), body="", request_id=key())
        self.post(self.owner, self.url + "/issues/1/comments", body="Another", request_id=key())
        other = self.post(self.reader, "/api/v1/repos", name="secret").json()
        call_command("grant", "river/secret", "lab", "reader")
        other_url = f"/api/v1/repos/{other['id']}/issues"
        self.post(self.owner, other_url, title="hidden", body="", request_id=key())
        self.post(self.reader, other_url + "/1/comments", body="hidden", request_id=key())
        call_command("revoke", "river/secret", "lab")
        first = self.owner.get(INBOX).json()
        self.assertEqual([n["number"] for n in first["items"]], list(range(51, 1, -1)))
        self.assertEqual(first["next"], first["items"][-1]["id"])
        second = self.owner.get(INBOX + "&before=" + str(first["next"])).json()
        self.assertIsNone(second["next"])
        self.assertEqual([n["number"] for n in second["items"]], [1])
        boundary = self.owner.get(INBOX + "&before=" + str(first["items"][0]["id"])).json()
        self.assertIsNone(boundary["next"])
        self.assertEqual(len(boundary["items"]), 50)
        for query in (
            "",
            "state=",
            "state=all",
            "state=inbox&state=inbox",
            "state=done&extra=x",
            "state=inbox&before=1&before=2",
            "state=inbox&before=",
            "state=inbox&before=0",
            "state=inbox&before=01",
            "state=inbox&before=1234567890123456789",
        ):
            self.error(self.owner.get(NOTICES + "?" + query), 400, "invalid_input")

    def test_failed_delivery_or_receipt_rolls_back_the_event(self):
        with patch.object(Notice.objects, "create", side_effect=OperationalError):
            self.error(
                self.post(self.member, self.pulls, **self.request), 503, "service_unavailable"
            )
        self.assertFalse(Pull.objects.exists())
        draft = dict(title="Retry", body="", request_id=key())
        with patch.object(Receipt, "save", side_effect=OperationalError):
            self.error(
                self.post(self.member, self.url + "/issues", **draft), 503, "service_unavailable"
            )
        self.assertFalse(Issue.objects.exists())
        self.assertFalse(Notice.objects.exists())
        self.assertEqual(self.post(self.member, self.url + "/issues", **draft).json()["number"], 1)
        self.assertEqual(Notice.objects.count(), 1)

    def test_reciprocal_pull_links_are_local_and_ordered(self):
        self.create()
        self.request["request_id"] = key()
        self.create()
        for number in (1, 2):
            self.post(
                self.reader, self.url + "/issues", title=str(number), body="", request_id=key()
            )

        def link(issue, pull, action="add"):
            return self.post(
                self.member,
                f"{self.url}/issues/{issue}/links",
                kind="pull",
                action=action,
                target=str(pull),
                request_id=key(),
            )

        for issue, pull in ((1, 2), (1, 1), (1, 1), (2, 1)):
            self.assertEqual(link(issue, pull).json(), {"ok": True})
        self.assertEqual(self.reader.get(self.url + "/issues/1").json()["pulls"], [1, 2])
        self.assertEqual(
            self.reader.get(self.detail + "/issues").json(),
            self.reader.get(self.url + "/issues").json(),
        )
        self.assertEqual(link(1, 1, "remove").status_code, 200)
        self.assertEqual(self.reader.get(self.url + "/issues/1").json()["pulls"], [2])
        self.error(link(1, 3, "remove"), 404, "not_found")
        self.error(self.reader.get(self.pulls + "/3/issues"), 404, "not_found")
        call_command("revoke", "lab/relay", "river")
        self.error(self.reader.get(self.detail + "/issues"), 404, "repository_not_found")
