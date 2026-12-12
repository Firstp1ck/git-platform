import base64
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client

from hosting.access import principal
from hosting.api import fields
from hosting.browse import refs
from hosting.git import git, initialize
from hosting.models import Comment, Notice, Pull, Repository, ReviewThread

from .base import client_for
from .test_accounts import TOKENS, bearer, issuance, sign_in
from .test_identity import EXAMPLES
from .test_inbox import INBOX
from .test_reviews import ReviewCase, key


class PermissionTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.thread = dict(self.comment, side="new", line="2", path="notes.txt")
        self.threads = self.detail + "/threads"
        self.comments = self.detail + "/comments"
        self.issue = {"body": "", "title": "Bug", "request_id": key()}

    def publish(self, visibility="public"):
        self.assertEqual(
            self.post(
                self.owner,
                self.url + "/visibility",
                visibility=visibility,
                confirm="lab/relay",
                request_id=key(),
            ).json(),
            {"ok": True},
        )

    def scoped(self, username, scope):
        return self.post(sign_in(username), TOKENS, **issuance(scope)).json()["token"]

    def test_guest_reaches_discussion_and_search_until_unpublished(self):
        self.create()
        self.post(self.member, self.comments, **self.comment)
        root = self.post(self.member, self.threads, **self.thread).json()
        self.post(self.member, self.url + "/issues", **self.issue)
        self.post(
            self.owner,
            self.url + "/issues/1/links",
            kind="pull",
            target="1",
            action="add",
            request_id=key(),
        )
        self.publish()
        self.assertEqual(self.client.get(self.threads).json()["items"], [root])
        routes = [
            "/branches",
            "/tree?ref=main&path=",
            "/blob?ref=main&path=notes.txt",
            "/search?ref=main&q=before",
            "/pulls",
            "/pulls/1",
            "/pulls/1/files",
            f"/pulls/1/patch?path=notes.txt&base_oid={self.base}&head_oid={self.head}",
            "/pulls/1/threads",
            "/issues",
            "/issues/1",
            "/pulls/1/issues",
        ]
        for route in routes:
            url = self.url + route
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(response.json(), self.owner.get(url).json())
            self.error(
                self.client.get(url, HTTP_AUTHORIZATION="Bearer bad"), 401, "invalid_credentials"
            )
        self.error(self.client.get(INBOX), 401, "auth_required")
        self.error(self.client.get("/api/v1/repos"), 401, "auth_required")
        self.error(self.client.get("/api/v1/repos/404"), 401, "auth_required")
        self.publish("private")
        for route in routes:
            self.error(self.client.get(self.url + route), 401, "auth_required")

    def test_scoped_owner_cannot_administer_or_escape_scope(self):
        token = bearer(self.scoped("lab", "write"))
        self.publish()
        self.assertEqual(
            token.get(self.url).json(),
            dict(self.repo, role="writer", visibility="public", can_administer=False),
        )
        self.assertEqual(self.post(token, self.pulls, **self.request).status_code, 200)
        owner = User.objects.get(username="lab")
        Repository.objects.bulk_create(
            [
                Repository(owner=owner, name=f"public{i}", ready=True, visibility="public")
                for i in range(55)
            ]
        )
        self.assertEqual([row["id"] for row in token.get("/api/v1/explore").json()["items"]], [1])
        self.assertEqual([row["id"] for row in token.get("/api/v1/repos").json()["items"]], [1])
        self.error(token.get("/api/v1/repos/2"), 404, "repository_not_found")
        self.error(token.get("/api/v1/repos/2/issues"), 404, "repository_not_found")
        self.error(token.get("/api/v1/repos/2/access"), 404, "repository_not_found")
        for url in ("/access", "/audit"):
            self.error(token.get(self.url + url), 403, "forbidden")
        for url in (
            "/visibility",
            "/requests",
            "/access",
            "/teams",
            "/teams/members",
            "/requests/decision",
        ):
            self.error(self.post(token, self.url + url), 403, "forbidden")
        self.error(self.post(token, "/api/v1/repos", name="extra"), 403, "forbidden")

    def test_scope_intersection_and_membership_only_inbox(self):
        call_command("grant", "lab/relay", "alex", "writer")
        reader = bearer(self.scoped("alex", "read"))
        writer = bearer(self.scoped("alex", "write"))
        self.assertEqual(self.post(writer, self.pulls, **self.request).status_code, 200)
        self.assertEqual(self.post(writer, self.threads, **self.thread).status_code, 200)
        self.assertEqual(self.post(writer, self.url + "/issues", **self.issue).status_code, 200)
        self.assertEqual(self.post(self.owner, self.comments, **self.comment).status_code, 200)
        notice = writer.get(INBOX).json()["items"][0]
        self.assertEqual(reader.get(INBOX).json()["items"], [notice])
        notice_url = f"/api/v1/notifications/{notice['id']}/state"
        state = {"state": "done", "request_id": key()}
        self.error(self.post(reader, "/api/v1/notifications/999/state", **state), 404, "not_found")
        self.error(self.post(reader, notice_url, **state), 403, "forbidden")
        self.assertEqual(self.post(writer, notice_url, **state).status_code, 200)
        self.error(self.post(reader, notice_url, **state), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertEqual(
            writer.get(self.url).json(), dict(EXAMPLES["downgraded_write_token"], id=1)
        )
        self.assertEqual(self.post(writer, self.comments, **self.comment).status_code, 200)
        thread_state = self.threads + "/1/state"
        change = {"state": "resolved", "request_id": key()}
        self.assertEqual(self.post(writer, thread_state, **change).status_code, 200)
        self.error(self.post(writer, self.pulls, **self.request), 403, "forbidden")
        self.error(
            self.post(writer, self.url + "/issues/1/state", state="closed", request_id=key()),
            403,
            "forbidden",
        )
        self.publish()
        call_command("revoke", "lab/relay", "alex")
        for url, data in [
            (self.comments, self.comment),
            (self.threads, self.thread),
            (thread_state, change),
            (self.url + "/issues", self.issue),
        ]:
            self.error(self.post(self.member, url, **data), 403, "forbidden")
            self.error(self.post(reader, url, **data), 404, "repository_not_found")
        count = Notice.objects.count()
        self.post(self.owner, self.comments, **dict(self.comment, request_id=key()))
        self.assertEqual(Notice.objects.count(), count)
        for client in (reader, writer):
            self.error(client.get(self.url), 404, "repository_not_found")
            self.assertEqual(client.get("/api/v1/explore").json(), {"items": [], "next": None})
            self.assertEqual(client.get("/api/v1/repos").json(), {"items": []})
        for client in (reader, writer, self.member):
            self.assertEqual(
                client.get("/api/v1/notifications?state=done").json(), {"items": [], "next": None}
            )
            self.error(self.post(client, notice_url, **state), 404, "not_found")
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.post(reader, thread_state, **change), 403, "forbidden")
        self.error(self.post(reader, self.threads, **self.thread), 403, "forbidden")
        self.error(self.post(reader, self.comments, **self.comment), 403, "forbidden")

    def test_filtered_inbox_before_page_and_state(self):
        reader = bearer(self.scoped("lab", "read"))
        self.post(self.member, self.url + "/issues", **self.issue)
        original = reader.get(INBOX).json()["items"]
        self.assertEqual(len(original), 1)
        other = self.post(self.owner, "/api/v1/repos", name="other").json()
        call_command("grant", "lab/other", "alex", "reader")
        for _ in range(51):
            self.post(
                self.member,
                f"/api/v1/repos/{other['id']}/issues",
                **dict(self.issue, request_id=key()),
            )
        latest = self.owner.get(INBOX).json()["items"][0]["id"]
        self.assertEqual(reader.get(INBOX).json(), {"items": original, "next": None})
        self.error(
            self.post(
                reader, f"/api/v1/notifications/{latest}/state", state="done", request_id=key()
            ),
            404,
            "not_found",
        )

    def test_early_review_replays_revalidate_revoked_tokens(self):
        call_command("grant", "lab/relay", "alex", "writer")
        for url, data in [
            (self.pulls, self.request),
            (self.comments, self.comment),
            (self.threads, self.thread),
        ]:
            client = client_for("alex")
            self.assertEqual(self.post(client, url, **data).status_code, 200)

            def revoke(*args):
                parsed = fields(*args)
                call_command("revoke_token", "alex")
                return parsed

            target = "hosting.collaboration.fields" if url == self.threads else "hosting.api.fields"
            with patch(target, revoke):
                self.error(self.post(client, url, **data), 401, "invalid_credentials")

    def test_success_and_failure_after_git_recheck_credentials(self):
        self.create()
        call_command("grant", "lab/relay", "alex", "writer")
        for url, data in [
            (self.pulls, self.request),
            (self.comments, self.comment),
            (self.threads, self.thread),
        ]:
            for fail in (False, True):
                client = client_for("alex")

                def revoke(*args, fail=fail):
                    call_command("revoke_token", "alex")
                    return {} if fail else refs(*args)

                with patch("hosting.reviews.refs", revoke):
                    self.error(self.post(client, url, **data), 401, "invalid_credentials")
        self.assertEqual(Pull.objects.count(), 1)
        self.assertFalse(Comment.objects.exists())
        self.assertFalse(ReviewThread.objects.exists())

    def test_session_loss_and_inactive_account_during_git(self):
        self.create()
        session = sign_in("alex")

        def logout(*args):
            session.session.delete()
            return refs(*args)

        with patch("hosting.reviews.refs", logout):
            self.error(self.post(session, self.comments, **self.comment), 401, "auth_required")

        def deactivate(*args):
            User.objects.filter(username="alex").update(is_active=False)
            return refs(*args)

        with patch("hosting.reviews.refs", deactivate):
            self.error(
                self.post(self.member, self.threads, **self.thread), 401, "invalid_credentials"
            )
        self.assertFalse(Comment.objects.exists())
        self.assertFalse(ReviewThread.objects.exists())

    def test_reservation_loses_credential_before_publication(self):
        def revoke(repo):
            initialize(repo)
            call_command("revoke_token", "lab")

        with patch("hosting.api.initialize", revoke):
            self.error(
                self.post(self.owner, "/api/v1/repos", name="reserved"), 401, "invalid_credentials"
            )
        pending = Repository.objects.get(name="reserved")
        self.assertFalse(pending.ready)
        self.assertEqual(
            self.post(client_for("lab"), "/api/v1/repos", name="reserved").json()["id"], pending.pk
        )

    def test_revoked_token_cannot_use_a_later_grant(self):
        def change_access(*args):
            actor = principal(*args)
            call_command("revoke_token", "alex")
            call_command("grant", "lab/relay", "alex", "writer")
            return actor

        for service, discovery in (
            ("git-receive-pack", True),
            ("git-receive-pack", False),
            ("git-upload-pack", True),
            ("git-upload-pack", False),
        ):
            call_command("grant", "lab/relay", "alex", "writer")
            secret = self.scoped("alex", "write")
            if service == "git-receive-pack":
                call_command("grant", "lab/relay", "alex", "reader")
            else:
                call_command("revoke", "lab/relay", "alex")
            auth = "Basic " + base64.b64encode(f"alex:{secret}".encode()).decode()
            client = Client(HTTP_AUTHORIZATION=auth)
            root = "/git/lab/relay.git/"
            with patch("hosting.transport.principal", change_access):
                if discovery:
                    response = client.get(root + "info/refs?service=" + service)
                else:
                    response = client.post(
                        root + service, b"0000", content_type=f"application/x-{service}-request"
                    )
            self.error(response, 401, "invalid_credentials")

    def test_git_public_discovery_rpc_and_scopes(self):
        root = "/git/lab/relay.git/"
        read = root + "info/refs?service=git-upload-pack"
        write = root + "info/refs?service=git-receive-pack"

        def basic(scope):
            secret = self.scoped("lab", scope)
            return Client(
                HTTP_AUTHORIZATION="Basic " + base64.b64encode(f"lab:{secret}".encode()).decode()
            )

        reader, writer = basic("read"), basic("write")
        self.assertEqual(reader.get(read).status_code, 200)
        self.error(reader.get(write), 403, "forbidden")
        self.assertEqual(writer.get(write).status_code, 200)
        self.publish()
        with patch("hosting.transport.git", wraps=git) as run:
            self.assertEqual(self.client.get(read).status_code, 200)
            self.assertNotIn("REMOTE_USER", run.call_args.kwargs["env"])
        self.error(
            self.client.get(read, HTTP_AUTHORIZATION="Basic bad"), 401, "invalid_credentials"
        )
        for response in (
            self.client.get(write),
            self.client.post(
                root + "git-receive-pack",
                b"x",
                content_type="application/x-git-receive-pack-request",
            ),
        ):
            self.error(response, 401, "auth_required")
            self.assertIn("Basic", response["WWW-Authenticate"])
        self.publish("private")
        self.error(
            self.client.post(
                root + "git-upload-pack", b"x", content_type="application/x-git-upload-pack-request"
            ),
            401,
            "auth_required",
        )

    def test_notice_revalidates_credentials_before_row_lookup(self):
        def revoke(request):
            actor = principal(request)
            call_command("revoke_token", "alex")
            return actor

        with patch("hosting.api.principal", revoke):
            self.error(
                self.post(
                    self.member, "/api/v1/notifications/999/state", state="done", request_id=key()
                ),
                401,
                "invalid_credentials",
            )
