import base64
from unittest.mock import patch

from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, transaction
from django.test import Client

from hosting.models import (
    Activity,
    Alias,
    Audit,
    Card,
    Issue,
    IssueComment,
    Notice,
    Project,
    Repository,
)

from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_reviews import ReviewCase, key

API = "/api/v1"
EXPLORE = API + "/explore"
LAB = API + "/people/lab"


class DiscoveryCase(ReviewCase):
    def write(self, client, path, /, **data):
        return self.post(client, path, **{"request_id": key(), **data})

    def change(self, path, client=None, **data):
        response = self.write(client or self.owner, self.url + path, **data)
        self.assertEqual(response.json(), {"ok": True}, response.content)

    def publish(self, state="public", **kwargs):
        self.change("/visibility", visibility=state, confirm="lab/relay", **kwargs)

    def scoped(self, user="alex", scope="read", repo="1"):
        token = self.post(sign_in(user), TOKENS, **issuance(scope, repo_id=repo)).json()["token"]
        return bearer(token)


class DiscoveryTests(DiscoveryCase):
    def test_activity_cannot_follow_a_comment_into_another_repository(self):
        self.publish()
        self.write(self.owner, self.url + "/issues", title="Visible", body="")
        self.write(self.owner, self.url + "/issues/1/comments", body="Comment")
        public = Repository.objects.get()
        private = Repository.objects.create(owner=public.owner, name="private", ready=True)
        secret = Issue.objects.create(repo=private, author=public.owner, number=1, title="Hidden")
        other = public.grant_set.get().user
        for write in (
            lambda: IssueComment.objects.update(issue=secret),
            lambda: IssueComment.objects.update(author=other),
            lambda: Issue.objects.filter(repo=public).update(author=other),
        ):
            with self.subTest(write=write), self.assertRaises(IntegrityError), transaction.atomic():
                write()
        rows = self.client.get(LAB + "/activity").json()["items"]
        self.assertEqual([r["title"] for r in rows], ["Visible", "Visible"])
        # Remove the legitimate row first so uniqueness cannot mask an
        # inconsistent actor or repository on a fresh activity insert.
        Activity.objects.filter(issue=secret).delete()
        for actor, repo in ((other, private), (secret.author, public)):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Activity.objects.create(actor=actor, repo=repo, issue=secret)

    def test_alias_and_visibility_identity_survive_direct_writes(self):
        self.publish()
        self.change("/rename", name="new")
        original = Repository.objects.get()
        other = Repository.objects.create(owner=original.owner, name="other", ready=True)
        with self.subTest("alias"), self.assertRaises(IntegrityError), transaction.atomic():
            Alias.objects.update(repo=other)
        with connection.cursor() as cursor:
            for sql in (
                """INSERT OR REPLACE INTO hosting_alias(owner_id, name, repo_id)
                   SELECT owner_id, 'relay', id FROM hosting_repository WHERE name='other'""",
                """INSERT OR REPLACE INTO hosting_repository
                   (id,owner_id,name,ready,visibility,visibility_version)
                   SELECT id,owner_id,name,ready,'private',0 FROM hosting_repository WHERE name='new'""",
            ):
                with self.subTest(sql=sql), self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(sql)
        self.assertEqual(self.owner.get(API + "/resolve/lab/relay").json()["id"], original.pk)
        original.refresh_from_db()
        self.assertEqual((original.visibility, original.visibility_version), ("public", 1))

    def test_activity_without_notifications_and_profile_visibility(self):
        self.error(self.client.get(LAB), 404, "not_found")
        bio = API + "/account/profile"
        self.error(self.write(self.owner, bio, bio="a" * 501), 400, "invalid_input")
        data = {"bio": "🌱" * 500, "request_id": key()}
        self.assertEqual(self.write(self.owner, bio, **data).json(), {"ok": True})
        self.assertEqual(self.owner.get(LAB).json()["bio"], data["bio"])
        self.write(self.owner, bio, bio="")
        self.write(self.owner, bio, **data)
        self.assertEqual(self.owner.get(LAB).json()["bio"], "")
        self.assertEqual(
            self.member.get(API + "/people/alex").json(),
            {"user": "alex", "bio": "", "repositories": 0, "contributions": 0},
        )
        self.error(self.scoped().get(API + "/people/alex"), 404, "not_found")
        self.write(self.owner, self.url + "/issues", title="Bug", body="")
        self.write(self.owner, self.url + "/issues/1/comments", body="fixed")
        self.create()
        self.post(self.owner, self.detail + "/comments", **self.comment)
        thread = self.write(
            self.owner,
            self.detail + "/threads",
            **self.tips,
            body="see",
            line="2",
            path="notes.txt",
            side="new",
        ).json()
        reply = {"body": "ok", "request_id": key()}
        for _ in range(2):
            self.write(self.owner, self.detail + f"/threads/{thread['id']}/replies", **reply)
        self.assertFalse(Notice.objects.exists())
        self.assertEqual(Activity.objects.count(), 6)
        self.publish()
        self.assertEqual(
            self.client.get(LAB).json(),
            {"user": "lab", "bio": "", "repositories": 1, "contributions": 6},
        )
        self.assertEqual(self.client.get(LAB + "/repos").json()["items"][0]["id"], 1)
        rows = self.client.get(LAB + "/activity").json()["items"]
        self.assertEqual(
            [r["kind"] for r in rows],
            ["reply", "thread", "comment", "pull", "issue_comment", "issue"],
        )
        self.assertEqual([r["thread_id"] for r in rows], [thread["id"]] * 2 + [None] * 4)
        self.assertEqual(self.owner.get(API + "/activity?before=5").json()["items"], rows[2:])
        self.publish("private")
        for suffix in ("", "/repos", "/activity"):
            self.error(self.client.get(LAB + suffix), 404, "not_found")
        with patch("hosting.issues.notify", side_effect=OperationalError):
            self.error(
                self.write(self.owner, self.url + "/issues", title="Broken", body=""),
                503,
                "service_unavailable",
            )
        self.assertEqual(Activity.objects.count(), 6)
        self.assertEqual(Issue.objects.count(), 1)

    def test_stars_scopes_and_loss_of_access(self):
        self.publish()
        self.write(self.owner, self.url + "/issues", title="Test", body="")
        star = {"state": "starred", "request_id": key()}
        self.change("/star", self.member, **star)
        self.change("/star", self.member, state="starred")
        reader = self.scoped()
        self.assertEqual(
            reader.get(self.url + "/social").json(),
            {"stars": 1, "starred": True, "source": None, "can_star": False, "can_fork": False},
        )
        self.assertEqual(
            reader.get(self.url + "/stargazers").json()["items"], [{"id": 1, "user": "alex"}]
        )
        for path in ("/starred", "/activity"):
            self.error(self.client.get(API + path), 401, "auth_required")
            self.assertEqual(len(reader.get(API + path).json()["items"]), 1)
        for scoped in (reader, self.scoped("lab", "write")):
            for path in (
                self.url + "/star",
                self.url + "/forks",
                self.url + "/rename",
                API + "/account/profile",
            ):
                self.error(self.write(scoped, path, **star), 403, "forbidden")
            self.error(scoped.get(API + "/account/forks"), 403, "forbidden")
        call_command("revoke", "lab/relay", "alex")
        self.error(self.member.get(self.url + "/stargazers"), 403, "forbidden")
        self.error(self.client.get(self.url + "/stargazers"), 401, "auth_required")
        self.assertEqual(len(self.member.get(API + "/activity").json()["items"]), 1)
        self.assertFalse(reader.get(API + "/activity").json()["items"])
        self.publish("private")
        self.error(self.write(self.member, self.url + "/star", **star), 404, "repository_not_found")
        for path in ("/starred", "/activity"):
            self.assertFalse(self.member.get(API + path).json()["items"])
        self.publish()
        self.change("/star", self.member, state="unstarred")
        self.change("/star", self.member, **star)
        self.assertFalse(self.owner.get(self.url + "/stargazers").json()["items"])

    def test_explore_literal_filters_and_page_boundaries(self):
        self.publish()
        for q in ("", " ", "ü", "a" * 130, "\n"):
            self.error(self.client.get(EXPLORE, {"q": q}), 400, "invalid_input")
        for q in ("la_", "%", "a b", "a" * 129):
            self.assertEqual(self.client.get(EXPLORE, {"q": q}).json()["items"], [])
        repo = Repository.objects.get()
        Repository.objects.bulk_create(
            [
                Repository(owner=repo.owner, name=f"other{i}", ready=True, visibility="public")
                for i in range(51)
            ]
        )
        self.assertEqual(self.client.get(EXPLORE).json()["next"], 3)
        self.assertEqual(
            self.client.get(EXPLORE, {"q": "B/Re", "kind": "original"}).json()["items"][0]["id"], 1
        )
        self.error(self.client.get(EXPLORE, {"kind": "none"}), 400, "invalid_input")

    def test_aliases_current_git_capabilities_and_sql_namespace(self):
        old = API + "/resolve/lab/relay"
        first = {"name": "a" * 64, "request_id": key()}
        self.change("/rename", **first)
        self.change("/rename", name="b" * 64)
        self.change("/rename", **first)
        self.change("/rename", name="b" * 64)
        self.assertEqual(Audit.objects.filter(action="Rename repository").count(), 2)
        self.assertEqual(Audit.objects.last().subject, "a" * 64 + " -> " + "b" * 64)
        self.assertEqual(self.member.get(old).json()["name"], "b" * 64)
        self.error(self.write(self.owner, self.url + "/rename", name="relay"), 409, "repo_exists")
        self.error(self.post(self.owner, API + "/repos", name="relay"), 409, "repo_exists")
        call_command("grant", "lab/relay", "alex", "writer")
        token = self.member.defaults["HTTP_AUTHORIZATION"].split()[1]
        client = Client(
            HTTP_AUTHORIZATION="Basic " + base64.b64encode(f"alex:{token}".encode()).decode()
        )
        root = "/git/lab/relay.git/"
        discovery = root + "info/refs?service=git-receive-pack"
        self.assertEqual(client.get(discovery).status_code, 200)
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(
            client.post(
                root + "git-receive-pack",
                b"0000",
                content_type="application/x-git-receive-pack-request",
            ),
            403,
            "forbidden",
        )
        call_command("revoke", "lab/relay", "alex")
        self.error(self.member.get(old), 404, "repository_not_found")
        self.error(client.get(discovery), 404, "repository_not_found")
        repo = Repository.objects.get()
        for write in (
            lambda: Repository.objects.create(owner=repo.owner, name="relay"),
            lambda: Repository.objects.update(name="relay"),
            lambda: Alias.objects.create(owner=repo.owner, name=repo.name, repo=repo),
            lambda: Alias.objects.filter(name="relay").update(name=repo.name),
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                write()


class ProjectTests(DiscoveryCase):
    def test_board_moves_replay_limits_and_scope(self):
        self.publish()
        self.create()
        self.write(self.owner, self.url + "/issues", title="Bug", body="private text")
        projects = self.url + "/projects"
        self.error(self.write(self.member, projects, name="Board"), 403, "forbidden")
        self.assertEqual(self.write(self.owner, projects, name="Board").json(), {"id": 1})
        self.error(self.write(self.owner, projects, name="Board"), 409, "project_exists")
        board = projects + "/1"
        picker = self.url + "/project-targets?kind=issue"
        self.error(self.member.get(picker), 403, "forbidden")
        self.assertEqual(
            self.owner.get(picker).json()["items"],
            [{"number": 1, "kind": "issue", "title": "Bug", "state": "open"}],
        )
        move = {"number": "1", "column": "active", "kind": "issue", "request_id": key()}
        writer = self.scoped("lab", "write")
        for data in (
            move,
            dict(move, kind="pull", request_id=key()),
            dict(move, column="done", request_id=key()),
            move,
        ):
            self.assertEqual(self.write(writer, board + "/items", **data).json(), {"ok": True})
        self.change("/issues/1/state", state="closed")
        self.assertEqual(
            self.client.get(board).json()["items"],
            [
                {
                    "number": 1,
                    "kind": "pull",
                    "title": "Update notes",
                    "state": "open",
                    "column": "active",
                },
                {"number": 1, "kind": "issue", "title": "Bug", "state": "closed", "column": "done"},
            ],
        )
        repo = Repository.objects.get()
        project = Project.objects.get()
        other = Repository.objects.create(name="other", owner=repo.owner)
        foreign = Issue.objects.create(repo=other, author=repo.owner, number=1, title="Foreign")
        for write in (
            lambda: Card.objects.create(project=project, issue=foreign, column="active"),
            lambda: Card.objects.filter(issue__isnull=False).update(issue=foreign),
            lambda: Project.objects.update(repo=other),
            lambda: connection.cursor().execute(
                "INSERT OR REPLACE INTO hosting_project (id,name,repo_id) VALUES (1,'Board',%s)",
                [other.pk],
            ),
        ):
            with self.assertRaises(IntegrityError), transaction.atomic():
                write()
        rows = Issue.objects.bulk_create(
            [Issue(repo=repo, author=repo.owner, number=i, title="item") for i in range(2, 1001)]
        )
        Card.objects.bulk_create(
            [Card(project=project, issue=row, column="planned") for row in rows[:-1]]
        )
        self.error(
            self.write(self.owner, board + "/items", kind="issue", number="1000", column="done"),
            413,
            "limit_exceeded",
        )
        for number, column in (
            ("1000", "none"),
            ("1", "triage"),
            ("1", "none"),
            ("1000", "active"),
        ):
            self.change("/projects/1/items", kind="issue", number=number, column=column)
        self.assertEqual(Card.objects.count(), 1000)
        self.error(
            self.write(self.owner, board + "/items", kind="pull", number="1000", column="none"),
            404,
            "not_found",
        )

    def test_project_cap_picker_overflow_and_revoked_replay(self):
        repo = Repository.objects.get()
        projects = self.url + "/projects"
        for name in (" ", "x" * 81):
            self.error(self.write(self.owner, projects, name=name), 400, "invalid_input")
        call_command("grant", "lab/relay", "alex", "writer")
        first = {"name": "Board", "request_id": key()}
        self.assertEqual(self.write(self.member, projects, **first).json(), {"id": 1})
        Project.objects.bulk_create([Project(name=str(i), repo=repo) for i in range(99)])
        self.error(self.write(self.owner, projects, name="overflow"), 413, "limit_exceeded")
        self.assertEqual(self.write(self.member, projects, **first).json(), {"id": 1})
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.write(self.member, projects, **first), 403, "forbidden")
        Issue.objects.bulk_create(
            [Issue(repo=repo, author=repo.owner, number=i, title="item") for i in range(1, 1002)]
        )
        self.error(self.owner.get(self.url + "/project-targets?kind=issue"), 413, "limit_exceeded")
        self.change("/projects/1/items", kind="issue", number="1001", column="triage")
