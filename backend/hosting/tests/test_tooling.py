import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from hosting.access import principal
from hosting.models import Issue, Pull, Repository, Token

from .base import BackendCase
from .test_accounts import TOKENS, bearer, issuance, sign_in

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "docs/fixtures/tooling.json").read_bytes()
)
IDENTITY = "/api/v1/account/identity"
SCHEMA = "/api/v1/schema"
REPOS = "/api/v1/repos"


class ToolingTests(BackendCase):
    def test_bearer_identity(self):
        self.assertEqual(self.owner.get(IDENTITY).json(), EXAMPLES["identity"])
        self.error(self.client.get(IDENTITY), 401, "auth_required")
        browser = sign_in("alex")
        self.error(browser.get(IDENTITY), 403, "forbidden")
        self.assertEqual(browser.get(IDENTITY, **self.owner.defaults).json(), EXAMPLES["identity"])
        for path in (IDENTITY, SCHEMA):
            for header in ("", "Basic invalid", "Bearer bad", "Bearer run_" + "a" * 43):
                self.error(browser.get(path, HTTP_AUTHORIZATION=header), 401, "invalid_credentials")
            self.error(self.owner.get(path + "?fields=user"), 400, "invalid_input")
            self.error(self.owner.generic("GET", path, data=b"{}"), 400, "invalid_input")
            self.error(self.post(self.owner, path), 404, "not_found")
        package = self.post(
            sign_in(), "/api/v1/account/package-tokens", **issuance("download")
        ).json()["token"]
        self.error(bearer(package).get(IDENTITY), 401, "invalid_credentials")

    def test_scoped_identity_outlives_grant_but_not_revocation(self):
        call_command("grant", "lab/relay", "alex", "writer")
        session = sign_in("alex")
        clients = {}
        for scope in ("read", "write"):
            token = self.post(session, TOKENS, **issuance(scope)).json()
            clients[scope] = bearer(token["token"])
            self.assertEqual(clients[scope].get(REPOS + "?fields=id").json()["items"], [{"id": 1}])
        call_command("revoke", "lab/relay", "alex")
        for scope, client in clients.items():
            expected = dict(EXAMPLES["read_identity"], repo_id=1, scope=scope)
            self.assertEqual(client.get(IDENTITY).json(), expected)
            self.assertEqual(client.get(REPOS + "?fields=id").json(), {"items": [], "next": None})
            self.error(client.get(self.url + "/issues?limit=1"), 404, "repository_not_found")
        call_command("revoke_token", "alex")
        for client in (self.member, *clients.values()):
            self.error(client.get(IDENTITY), 401, "invalid_credentials")

    def test_token_revoked_between_lookup_and_identity(self):
        def revoke(request):
            actor = principal(request)
            Token.objects.filter(pk=actor.token.pk).delete()
            return actor

        with patch("hosting.api.principal", revoke):
            self.error(self.owner.get(IDENTITY), 401, "invalid_credentials")

    def test_repository_membership_before_page_and_legacy_order(self):
        lab = User.objects.get(username="lab")
        alex = User.objects.get(username="alex")
        second = Repository.objects.create(owner=lab, name="second", ready=True)
        Repository.objects.create(owner=alex, name="public", ready=True, visibility="public")
        Repository.objects.create(owner=lab, name="unfinished")
        legacy = self.owner.get(REPOS).json()
        self.assertEqual(
            legacy,
            {
                "items": [
                    self.repo,
                    dict(
                        self.repo,
                        id=second.id,
                        name="second",
                        clone_url="http://127.0.0.1:8000/git/lab/second.git",
                    ),
                ]
            },
        )
        self.assertEqual(
            self.owner.get(REPOS + "?limit=25").json(),
            {"items": legacy["items"][::-1], "next": None},
        )
        with CaptureQueriesContext(connection) as queries:
            names = self.owner.get(REPOS + "?fields=id,name&limit=1").json()
        self.assertEqual(names, {"items": [{"id": second.id, "name": "second"}], "next": second.id})
        for query in queries:
            if 'FROM "hosting_repository"' in query["sql"]:
                self.assertNotIn('"username"', query["sql"])
        self.error(self.client.get(REPOS + "?fields=name"), 401, "auth_required")
        for name in ("relay", "second"):
            call_command("grant", "lab/" + name, "alex", "reader")
        scoped = bearer(self.post(sign_in("alex"), TOKENS, **issuance()).json()["token"])
        self.assertEqual(
            scoped.get(REPOS + "?fields=name,can_push").json(),
            {"items": [{"name": "relay", "can_push": False}], "next": None},
        )
        self.assertEqual(
            self.member.get(REPOS + "?fields=name&limit=2").json(),
            {"items": [{"name": "public"}, {"name": "second"}], "next": second.id},
        )
        call_command("revoke", "lab/relay", "alex")
        self.assertEqual(
            self.member.get(REPOS + f"?before={second.id}").json(), {"items": [], "next": None}
        )

    def test_project_before_legacy_repository_ceiling(self):
        lab = User.objects.get(username="lab")
        Repository.objects.bulk_create(
            [Repository(owner=lab, name=f"project-{n}", ready=True) for n in range(1000)]
        )
        self.error(self.owner.get(REPOS), 413, "limit_exceeded")
        self.assertEqual(
            self.owner.get(REPOS + "?fields=name&limit=1").json(),
            {"items": [{"name": "project-999"}], "next": 1001},
        )

    def test_local_numbers_projection_and_legacy_shape(self):
        repo = Repository.objects.get()
        parent = None
        for number in (31, 8, 52):
            data = dict(
                repo=repo, author=repo.owner, title=str(number), body="large text", number=number
            )
            parent = Issue.objects.create(**data, parent=parent)
            pull = Pull.objects.create(**data, request_id=uuid4(), base="main", head="topic")
        pull.lifecycle.state = "closed"
        pull.lifecycle.save()
        for kind in ("issues", "pulls"):
            path = self.url + "/" + kind
            legacy = self.owner.get(path).json()
            self.assertEqual(set(legacy), {"items"})
            rows = legacy["items"]
            self.assertEqual([row["number"] for row in rows], [52, 31, 8])
            self.assertEqual(
                self.owner.get(path + "?before=999999999999999999").json(),
                {"items": rows, "next": None},
            )
            self.assertEqual(
                self.owner.get(path + "?fields=title&limit=1&before=52").json(),
                {"items": [{"title": "31"}], "next": 31},
            )
            self.assertEqual(
                self.owner.get(path + "?fields=title&limit=1&before=31").json(),
                {"items": [{"title": "8"}], "next": None},
            )
            self.assertEqual(self.owner.get(path + "?before=8").json(), {"items": [], "next": None})
            with CaptureQueriesContext(connection) as queries:
                result = self.owner.get(path + "?fields=title").json()
            self.assertEqual(result["items"], [{"title": str(n)} for n in (52, 31, 8)])
            for query in queries:
                self.assertNotIn('"body"', query["sql"])
            self.error(self.client.get(path + "?fields=title"), 401, "auth_required")
        self.assertEqual(
            self.owner.get(self.url + "/issues?fields=parent").json()["items"],
            [{"parent": 8}, {"parent": None}, {"parent": 31}],
        )
        self.assertEqual(
            self.owner.get(self.url + "/pulls?fields=body,state&limit=1").json(),
            {"items": [{"body": "large text", "state": "closed"}], "next": 52},
        )
        repo.visibility = "public"
        repo.save()
        for path in (self.url + "/issues", self.url + "/pulls"):
            self.assertEqual(
                self.client.get(path + "?fields=number&limit=1").json(),
                {"items": [{"number": 52}], "next": 52},
            )
            self.error(bearer("bad").get(path + "?fields=number"), 401, "invalid_credentials")

    def test_default_page_size(self):
        repo = Repository.objects.get()
        Issue.objects.bulk_create(
            [Issue(repo=repo, author=repo.owner, number=n, title=str(n)) for n in range(1, 27)]
        )
        path = self.url + "/issues"
        self.assertEqual(len(self.owner.get(path).json()["items"]), 26)
        self.assertEqual(
            self.owner.get(path + "?fields=number").json(),
            {"items": [{"number": n} for n in range(26, 1, -1)], "next": 2},
        )

    def test_invalid_projection_parameters(self):
        for path, hidden in (
            (REPOS, "ready"),
            (self.url + "/issues", "body"),
            (self.url + "/pulls", "request_id"),
        ):
            for query in (
                "limit=0",
                "limit=26",
                "limit=01",
                "limit=-1",
                "limit=1&limit=2",
                "limit=1.5",
                "before=",
                "before=01",
                "before=0",
                "before=1000000000000000000",
                "before=١",
                "before=1&before=1",
                "fields=",
                "fields=title&fields=title",
                "fields=name,name",
                "fields=title,title",
                "fields=,title",
                "fields=name,",
                "fields=author__password",
                "fields=" + hidden,
                "fields=%FF",
                "fields=%",
                "unknown=1",
                "before=3&other=1",
            ):
                with self.subTest(path=path, query=query):
                    self.error(self.owner.get(path + "?" + query), 400, "invalid_input")

    def test_catalog_examples_and_clients(self):
        response = self.client.get(SCHEMA)
        self.assertEqual(response.status_code, 200)
        catalog = response.json()
        self.assertEqual(catalog, self.owner.get(SCHEMA).json())
        rows = catalog.pop("operations")
        expected = EXAMPLES["schema_example"].copy()
        for example in expected.pop("operations"):
            self.assertIn(example, rows)
        self.assertEqual(catalog, expected)
        self.assertEqual(
            [r["path"] for r in rows if r["method"] == "GET" and not r["client"]],
            EXAMPLES["generic_read_exclusions"],
        )
        self.assertEqual(
            [r["path"] for r in rows if r["method"] == "POST" and r["client"]],
            EXAMPLES["generic_writes"],
        )
