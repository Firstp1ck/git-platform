from uuid import uuid4

from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import Client

from hosting.models import Issue, IssueBlock, IssueComment, IssuePull, Pull, Receipt, Repository

from .base import BackendCase


class IssueTests(BackendCase):
    def setUp(self):
        super().setUp()
        call_command("grant", "lab/relay", "alex", "reader")
        self.issues = self.url + "/issues"
        self.first = self.issues + "/1"
        self.draft = {"title": "Clarify retry notes", "body": "", "request_id": str(uuid4())}

    def test_reader_discussion_and_immutable_replay(self):
        result = self.post(self.member, self.issues, **self.draft)
        self.assertEqual(result.status_code, 200, result.content)
        saved = result.json()
        self.assertEqual(
            saved,
            {
                "number": 1,
                "title": "Clarify retry notes",
                "author": "alex",
                "created_at": saved["created_at"],
                "parent": None,
                "state": "open",
            },
        )
        self.assertTrue(saved["created_at"].endswith("Z"))
        self.assertEqual(self.owner.get(self.issues).json(), {"items": [saved]})
        close = {"state": "closed", "request_id": str(uuid4())}
        state = self.first + "/state"
        self.error(self.post(self.member, state, **close), 403, "forbidden")
        self.assertEqual(self.post(self.owner, state, **close).json(), {"ok": True})
        message = {"body": "See the proposed change.", "request_id": str(uuid4())}
        url = self.first + "/comments"
        note = self.post(self.member, url, **message).json()
        self.assertEqual(
            note,
            {"id": 1, "author": "alex", "body": message["body"], "created_at": note["created_at"]},
        )
        self.assertEqual(self.post(self.member, url, **message).json(), note)
        self.assertEqual(self.post(self.member, self.issues, **self.draft).json(), saved)
        self.assertEqual(
            self.owner.get(self.first).json(),
            {
                **saved,
                "state": "closed",
                "body": "",
                "comments": [note],
                "children": [],
                "blocks": [],
                "blocked_by": [],
                "pulls": [],
            },
        )
        self.post(self.owner, state, state="open", request_id=str(uuid4()))
        self.assertEqual(self.post(self.owner, state, **close).json(), {"ok": True})
        self.assertEqual(self.member.get(self.first).json()["state"], "open")

    def add_issues(self, count):
        for index in range(count):
            result = self.post(
                self.owner, self.issues, title=f"Issue {index}", body="", request_id=str(uuid4())
            )
            self.assertEqual(result.json()["number"], index + 1)

    def link(self, source, kind, target, action="add", *, client=None, key=None):
        return self.post(
            client or self.owner,
            f"{self.issues}/{source}/links",
            kind=kind,
            target=str(target),
            action=action,
            request_id=key or str(uuid4()),
        )

    def test_separate_directed_graphs_and_exact_removal(self):
        self.add_issues(4)
        for kind in ("parent", "blocks"):
            self.error(self.link(1, kind, 1), 409, "relationship_conflict")
            self.error(self.link(1, kind, 7, "remove"), 404, "not_found")
            self.error(self.link(1, kind, 2, client=self.member), 403, "forbidden")
        for source, target in [(1, 2), (2, 3), (4, 2)]:
            self.assertEqual(self.link(source, "parent", target).json(), {"ok": True})
            self.assertEqual(self.link(target, "blocks", source).json(), {"ok": True})
        self.assertEqual(self.link(3, "blocks", 4).json(), {"ok": True})
        self.error(self.link(3, "parent", 1), 409, "relationship_conflict")
        self.error(self.link(1, "blocks", 3), 409, "relationship_conflict")
        self.error(self.link(1, "parent", 4), 409, "relationship_conflict")
        self.assertEqual(self.link(1, "parent", 2).json(), {"ok": True})
        self.assertEqual(self.link(1, "parent", 3, "remove").json(), {"ok": True})
        self.assertEqual(self.link(2, "blocks", 1).json(), {"ok": True})
        self.post(self.owner, self.issues + "/2/state", state="closed", request_id=str(uuid4()))
        second = self.member.get(self.issues + "/2").json()
        self.assertEqual(second["children"], [1, 4])
        self.assertEqual(second["blocks"], [1, 4])
        self.assertEqual(second["blocked_by"], [3])
        self.assertEqual(second["parent"], 3)
        self.assertEqual(second["state"], "closed")
        self.assertEqual(self.member.get(self.first).json()["state"], "open")
        for kind, source, target in (("parent", 1, 2), ("blocks", 2, 1)):
            key = str(uuid4())
            self.assertEqual(
                self.link(source, kind, target, "remove", key=key).json(), {"ok": True}
            )
            self.assertEqual(self.link(source, kind, target, "remove").json(), {"ok": True})
            self.assertEqual(self.link(source, kind, target).json(), {"ok": True})
            self.assertEqual(
                self.link(source, kind, target, "remove", key=key).json(), {"ok": True}
            )
        self.assertEqual(self.owner.get(self.issues + "/2").json(), second)
        self.assertEqual(self.link(1, "parent", 2, "remove").status_code, 200)
        self.assertEqual(self.link(2, "blocks", 1, "remove").status_code, 200)
        self.assertEqual(self.link(3, "parent", 1).status_code, 200)
        self.assertEqual(self.link(1, "blocks", 3).status_code, 200)
        self.assertEqual(
            [row["number"] for row in self.owner.get(self.issues).json()["items"]], [4, 3, 2, 1]
        )

    def test_receipt_identity_scope_and_access_before_replay(self):
        self.add_issues(2)
        same = str(uuid4())
        payload = {"body": "test", "request_id": same}
        url = self.first + "/comments"
        for client in (self.owner, self.member):
            self.assertEqual(self.post(client, url, **payload).status_code, 200)
        self.error(
            self.post(self.member, url, **dict(payload, body="test ")), 409, "request_id_conflict"
        )
        self.error(
            self.post(self.member, self.issues + "/2/comments", **payload),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.member, self.issues, title="other", **payload),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.member, self.first + "/state", state="closed", request_id=same),
            403,
            "forbidden",
        )
        other = self.post(self.member, "/api/v1/repos", name="other").json()
        other_url = f"/api/v1/repos/{other['id']}/issues"
        self.assertEqual(self.post(self.member, other_url, **self.draft).json()["number"], 1)
        self.error(
            self.post(self.member, other_url + "/1/comments", **payload), 409, "request_id_conflict"
        )
        self.error(self.link(1, "parent", 2, client=self.member), 403, "forbidden")
        self.error(
            self.post(
                self.member,
                other_url + "/1/links",
                kind="parent",
                target="2",
                action="add",
                request_id=str(uuid4()),
            ),
            404,
            "not_found",
        )
        call_command("grant", "lab/relay", "alex", "writer")
        key = str(uuid4())
        self.assertEqual(self.link(1, "parent", 2, client=self.member, key=key).status_code, 200)
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.link(1, "parent", 2, client=self.member, key=key), 403, "forbidden")
        call_command("revoke", "lab/relay", "alex")
        self.error(self.post(self.member, url, **payload), 404, "repository_not_found")
        self.error(self.member.get(self.issues), 404, "repository_not_found")
        self.error(self.member.get(self.first), 404, "repository_not_found")

    def test_input_and_output_budgets(self):
        for change in (
            {"title": "  "},
            {"title": "😀" * 201},
            {"body": "😀" * 4001},
            {"body": None},
            {"request_id": "invalid"},
            {"extra": "1"},
        ):
            self.error(
                self.post(self.member, self.issues, **dict(self.draft, **change)),
                400,
                "invalid_input",
            )
        self.error(self.member.get(self.issues + "?state=open"), 400, "invalid_input")
        self.error(
            self.member.post(
                self.issues,
                '{"title":"ignored","title":"x","body":"","request_id":"' + str(uuid4()) + '"}',
                content_type="application/json",
            ),
            400,
            "invalid_input",
        )
        self.draft.update(title="😀" * 200, body="😀" * 4000)
        self.assertEqual(self.post(self.member, self.issues, **self.draft).status_code, 200)
        self.error(
            self.post(self.owner, self.first + "/state", state="resolved", request_id=str(uuid4())),
            400,
            "invalid_input",
        )
        for target in ("", "0", "01", "-1", "١", "1" * 19):
            self.error(self.link(1, "parent", target), 400, "invalid_input")
        for body in (" \n", "x" * 4001):
            self.error(
                self.post(
                    self.member, self.first + "/comments", body=body, request_id=str(uuid4())
                ),
                400,
                "invalid_input",
            )
        issue = Issue.objects.get()
        Issue.objects.bulk_create(
            [
                Issue(repo=issue.repo, author=issue.author, title=issue.title, number=n, body="")
                for n in range(2, 1001)
            ]
        )
        IssueComment.objects.bulk_create(
            [IssueComment(issue=issue, author=issue.author, body=issue.body) for _ in range(100)]
        )
        self.error(
            self.post(self.member, self.first + "/comments", body="x", request_id=str(uuid4())),
            413,
            "limit_exceeded",
        )
        self.error(
            self.post(self.member, self.issues, **dict(self.draft, request_id=str(uuid4()))),
            413,
            "limit_exceeded",
        )
        self.assertEqual(self.post(self.member, self.issues, **self.draft).status_code, 200)
        for url, key, count in ((self.issues, "items", 1000), (self.first, "comments", 100)):
            response = self.member.get(url)
            self.assertLess(len(response.content), 8 * 1024**2)
            self.assertEqual(len(response.json()[key]), count)

    def test_session_access_and_csrf_apply_to_receipts(self):
        browser = Client(enforce_csrf_checks=True)
        self.error(browser.get(self.issues), 401, "auth_required")
        self.error(browser.get("/api/v1/notifications?state=inbox"), 401, "auth_required")
        self.assertTrue(browser.login(username="alex", password="local-test"))
        self.error(self.post(browser, self.issues, **self.draft), 403, "csrf_failed")
        browser.defaults["HTTP_X_CSRFTOKEN"] = browser.get("/api/v1/session").json()["csrf"]
        saved = self.post(browser, self.issues, **self.draft).json()
        self.assertEqual(saved["author"], "alex")
        self.assertEqual(self.post(self.member, self.issues, **self.draft).json(), saved)
        del browser.defaults["HTTP_X_CSRFTOKEN"]
        self.error(self.post(browser, self.issues, **self.draft), 403, "csrf_failed")

    def test_database_keeps_relationships_in_one_repository(self):
        self.add_issues(2)
        first, second = Issue.objects.order_by("number")
        other = Repository.objects.create(owner=first.author, name="other")
        foreign = Issue.objects.create(repo=other, author=first.author, title="Other", number=3)
        pull = Pull.objects.create(
            repo=first.repo,
            author=first.author,
            number=1,
            title="Fix",
            request_id=uuid4(),
            base="main",
            head="topic",
        )
        link = IssuePull.objects.create(issue=first, pull=pull)
        block = IssueBlock.objects.create(source=first, target=second)
        for row, statement in (
            (
                first,
                """INSERT OR REPLACE INTO hosting_issue
                (id, repo_id, author_id, number, title, body, created_at, state)
                SELECT id, %s, author_id, number, title, body, created_at, state
                FROM hosting_issue WHERE id = %s""",
            ),
            (
                pull,
                """INSERT OR REPLACE INTO hosting_pull
                (id, repo_id, author_id, number, title, body, created_at, base, head, request_id)
                SELECT id, %s, author_id, number, title, body, created_at, base, head, request_id
                FROM hosting_pull WHERE id = %s""",
            ),
        ):
            with self.subTest(model=row._meta.label), connection.cursor() as cursor:
                with self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(statement, [other.pk, row.pk])
                row.refresh_from_db()
                self.assertNotEqual(row.repo_id, other.pk)
        for write in (
            lambda: Issue.objects.create(
                repo=other, author=first.author, title="Bad", number=4, parent=first
            ),
            lambda: Issue.objects.filter(pk=first.pk).update(parent=foreign),
            lambda: IssueBlock.objects.create(source=first, target=foreign),
            lambda: IssueBlock.objects.filter(pk=block.pk).update(target=foreign),
            lambda: IssuePull.objects.create(issue=foreign, pull=pull),
            lambda: IssuePull.objects.filter(pk=link.pk).update(issue=foreign),
            lambda: Issue.objects.filter(pk=first.pk).update(repo=other),
            lambda: Pull.objects.filter(pk=pull.pk).update(repo=other),
            lambda: Issue.objects.filter(pk=foreign.pk).update(id=foreign.pk + 1),
            lambda: Pull.objects.filter(pk=pull.pk).update(id=pull.pk + 1),
        ):
            with self.subTest(write=write), self.assertRaises(IntegrityError), transaction.atomic():
                write()

    def test_database_rejects_duplicate_keys_and_invalid_edges(self):
        self.add_issues(2)
        first, second = Issue.objects.order_by("number")
        IssueBlock.objects.create(source=first, target=second)
        for target in (first, second):
            with self.assertRaises(IntegrityError), transaction.atomic():
                IssueBlock.objects.create(source=first, target=target)
        for update in ({"number": 2}, {"state": "invalid"}, {"parent": first}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Issue.objects.filter(pk=first.pk).update(**update)
        receipt = Receipt.objects.first()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Receipt.objects.create(
                author=receipt.author,
                request_id=receipt.request_id,
                endpoint="/another",
                payload_digest="0" * 64,
                response={"ok": True},
            )
