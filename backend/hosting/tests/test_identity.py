import json
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import OperationalError

from hosting.models import AccessRequest, Grant, Repository, Team, TeamMember

from .base import BackendCase

EXAMPLES = json.loads(
    (Path(__file__).resolve().parents[3] / "wiki/fixtures/identity.json").read_text()
)


class IdentityTests(BackendCase):
    def change(self, path, client=None, **data):
        response = self.post(
            client or self.owner, self.url + path, **{"request_id": str(uuid4()), **data}
        )
        self.assertEqual(response.json(), {"ok": True}, response.content)

    def publish(self, visibility="public"):
        self.change("/visibility", confirm="lab/relay", visibility=visibility)

    def test_public_access_and_private_default(self):
        self.client.defaults["HTTP_HOST"] = "127.0.0.1:8000"
        self.assertEqual(self.repo, dict(EXAMPLES["private"], id=1))
        self.assertEqual(self.client.get("/api/v1/explore").json(), {"items": [], "next": None})
        self.publish()
        visitor = dict(
            self.repo,
            role="visitor",
            can_push=False,
            can_administer=False,
            can_collaborate=False,
            visibility="public",
        )
        self.assertEqual(self.client.get(self.url).json(), visitor)
        self.assertEqual(self.member.get(self.url).json(), dict(visitor, can_request_access=True))
        self.assertEqual(self.member.get("/api/v1/repos").json(), {"items": []})
        self.assertEqual(
            self.client.get("/api/v1/explore").json(), {"items": [visitor], "next": None}
        )
        self.error(self.client.get(self.url, HTTP_AUTHORIZATION=""), 401, "invalid_credentials")
        self.error(self.post(self.member, self.url + "/issues"), 403, "forbidden")
        self.error(self.post(self.client, self.url + "/issues"), 401, "auth_required")
        self.publish("private")
        self.error(self.client.get(self.url), 401, "auth_required")
        self.error(self.member.get(self.url), 404, "repository_not_found")
        call_command("grant", "lab/relay", "alex", "reader")
        self.assertTrue(self.member.get(self.url).json()["can_collaborate"])

    def test_management_visibility_and_replay(self):
        for route in ("/access", "/audit"):
            self.error(self.member.get(self.url + route), 404, "repository_not_found")
            self.error(self.client.get(self.url + route), 401, "auth_required")
        self.error(
            self.post(self.member, self.url + "/requests", request_id=str(uuid4())),
            404,
            "repository_not_found",
        )
        for confirm in ("lab/Relay", "lab/relay ", "relay", "other/relay"):
            self.error(
                self.post(
                    self.owner,
                    self.url + "/visibility",
                    visibility="public",
                    confirm=confirm,
                    request_id=str(uuid4()),
                ),
                400,
                "invalid_input",
            )
        key = str(uuid4())
        data = {"visibility": "public", "confirm": "lab/relay", "request_id": key}
        self.change("/visibility", **data)
        for route in ("/access", "/audit"):
            self.error(self.member.get(self.url + route), 403, "forbidden")
            self.error(self.client.get(self.url + route), 401, "auth_required")
        self.error(self.post(self.member, self.url + "/visibility", **data), 403, "forbidden")
        self.error(
            self.post(self.owner, self.url + "/teams", name="a", role="reader", request_id=key),
            409,
            "request_id_conflict",
        )
        self.publish("private")
        self.change("/visibility", **data)
        self.error(self.client.get(self.url), 401, "auth_required")
        self.assertEqual(len(self.owner.get(self.url + "/audit").json()["items"]), 2)

    def test_team_union_audit_and_noops(self):
        User.objects.create_user("river")
        for name, role in (("z", "reader"), ("maintainers", "writer")):
            self.change("/teams", name=name, role=role)
            for user in ("river", "alex"):
                self.change("/teams/members", name=name, user=user, action="add")
        call_command("grant", "lab/relay", "alex", "reader")
        call_command("grant", "lab/relay", "alex", "reader")
        data = self.owner.get(self.url + "/access").json()
        self.assertEqual(data["members"], EXAMPLES["access"]["members"])
        self.assertEqual(
            data["teams"],
            [
                *EXAMPLES["access"]["teams"],
                {"name": "z", "role": "reader", "members": ["alex", "river"]},
            ],
        )
        events = self.owner.get(self.url + "/audit").json()["items"]
        self.assertEqual(len(events), 7)
        self.assertIsNone(events[0]["actor"])
        self.assertEqual(events[1]["actor"], "lab")
        self.assertIn("alex", events[1]["subject"])
        self.assertEqual(self.member.get(self.url).json()["role"], "writer")
        call_command("revoke", "lab/relay", "alex")
        self.assertEqual(self.member.get(self.url).json()["role"], "writer")
        for _ in range(2):
            self.change("/teams/members", name="maintainers", user="alex", action="remove")
            self.change("/access", user="alex", role="none")
        self.assertEqual(self.member.get(self.url).json()["role"], "reader")
        self.change("/teams", name="z", role="writer")
        self.assertEqual(self.member.get(self.url).json()["role"], "writer")
        for _ in range(2):
            self.change("/teams", name="z", role="none")
        self.error(self.member.get(self.url), 404, "repository_not_found")
        self.assertEqual(len(self.owner.get(self.url + "/audit").json()["items"]), 11)
        for path, fields, status in [
            ("/access", {"user": "lab", "role": "none"}, 400),
            ("/access", {"user": "lab", "role": "writer"}, 400),
            ("/access", {"user": "gone", "role": "none"}, 404),
            ("/teams/members", {"user": "alex", "name": "z", "action": "remove"}, 404),
            ("/teams", {"name": "Bad", "role": "reader"}, 400),
            ("/teams/members", {"user": "lab", "name": "maintainers", "action": "add"}, 400),
            ("/teams/members", {"user": "lab", "name": "maintainers", "action": "remove"}, 400),
        ]:
            self.error(
                self.post(self.owner, self.url + path, request_id=str(uuid4()), **fields),
                status,
                "invalid_input" if status == 400 else "not_found",
            )

    def test_inactive_accounts_can_be_removed_but_not_granted_access(self):
        self.publish()
        self.change("/requests", self.member)
        self.change("/teams", name="review", role="reader")
        self.change("/teams/members", name="review", user="alex", action="add")
        self.change("/access", user="alex", role="writer")
        account = User.objects.filter(username="alex")
        account.update(is_active=False)
        for path, data in (
            ("/access", {"role": "writer"}),
            ("/teams/members", {"name": "review", "action": "add"}),
            ("/requests/decision", {"decision": "approve"}),
        ):
            self.error(
                self.post(
                    self.owner, self.url + path, request_id=str(uuid4()), user="alex", **data
                ),
                404,
                "not_found",
            )
        self.change("/access", user="alex", role="none")
        self.change("/teams/members", name="review", user="alex", action="remove")
        self.change("/requests/decision", user="alex", decision="deny")
        self.assertEqual(self.owner.get(self.url + "/access").json()["requests"], [])
        account.update(is_active=True)
        self.assertEqual(self.member.get(self.url).json()["role"], "visitor")

    def test_requests_survive_unpublishing_and_approval_preserves_writer(self):
        self.publish()
        key = str(uuid4())
        for request_id in (key, key, str(uuid4())):
            self.change("/requests", self.member, request_id=request_id)
        self.assertEqual(len(self.owner.get(self.url + "/audit").json()["items"]), 2)
        self.assertEqual(self.member.get(self.url).json()["role"], "visitor")
        self.publish("private")
        self.assertEqual(
            [r["user"] for r in self.owner.get(self.url + "/access").json()["requests"]], ["alex"]
        )
        self.change("/requests/decision", user="alex", decision="approve")
        self.assertEqual(self.member.get(self.url).json()["role"], "reader")
        self.error(self.post(self.member, self.url + "/requests", request_id=key), 403, "forbidden")
        self.error(
            self.post(
                self.owner,
                self.url + "/requests/decision",
                user="alex",
                decision="deny",
                request_id=str(uuid4()),
            ),
            404,
            "not_found",
        )
        self.publish()
        self.change("/access", user="alex", role="none")
        self.change("/requests", self.member)
        self.change("/requests/decision", user="alex", decision="deny")
        self.assertTrue(self.member.get(self.url).json()["can_request_access"])
        self.change("/requests", self.member)
        self.change("/access", user="alex", role="writer")
        self.change("/requests/decision", user="alex", decision="approve")
        self.assertTrue(self.member.get(self.url).json()["can_push"])

    def test_explore_and_audit_pagination(self):
        owner = User.objects.get(username="lab")
        for i in range(51):
            Repository.objects.create(owner=owner, name=f"p{i}", ready=True, visibility="public")
            self.change("/teams", name=f"t{i}", role="reader")
        for url in ("/api/v1/explore", self.url + "/audit"):
            page = self.owner.get(url).json()
            self.assertEqual(len(page["items"]), 50)
            self.assertEqual(page["next"], page["items"][-1]["id"])
            older = self.owner.get(url, {"before": page["next"]}).json()
            self.assertEqual(len(older["items"]), 1)
            self.assertIsNone(older["next"])
            for query in ("?before=1&before=1", "?before=0", "?other=3"):
                self.error(self.owner.get(url + query), 400, "invalid_input")

    def test_legacy_direct_grant_overflow_and_bounds(self):
        repo = Repository.objects.get()
        users = User.objects.bulk_create([User(username=f"user-{i:04}") for i in range(1001)])
        Grant.objects.bulk_create([Grant(repo=repo, user=user, role="reader") for user in users])
        self.change("/teams", name="one", role="reader")
        url = self.url + "/access"
        data = self.owner.get(url).json()
        self.assertEqual(len(data["members"]), 1000)
        self.assertEqual(data["next"], "user-0999")
        last = self.owner.get(url, {"after": data["next"]}).json()
        self.assertEqual(last["members"], [{"user": "user-1000", "role": "reader"}])
        self.assertEqual(data["teams"], last["teams"])
        self.assertIsNone(last["next"])
        self.error(self.owner.get(url + "?after=UPPER"), 400, "invalid_input")
        self.publish()
        self.change("/requests", self.member)
        for path, data in [
            ("/access", {"user": "alex", "role": "reader"}),
            ("/requests/decision", {"user": "alex", "decision": "approve"}),
        ]:
            self.error(
                self.post(self.owner, self.url + path, request_id=str(uuid4()), **data),
                413,
                "limit_exceeded",
            )
        with self.assertRaises(CommandError):
            call_command("grant", "lab/relay", "alex", "reader")
        self.change("/access", user="user-1000", role="writer")
        for i in (999, 1000):
            self.change("/access", user=f"user-{i:04}", role="none")
        self.change("/requests/decision", user="alex", decision="approve")
        self.assertEqual(Grant.objects.count(), 1000)

    def test_team_and_request_limits(self):
        repo = Repository.objects.get()
        self.publish()
        teams = Team.objects.bulk_create(
            [Team(repo=repo, name=f"t{i}", role="writer") for i in range(1000)]
        )
        users = User.objects.bulk_create([User(username=f"member{i}") for i in range(1000)])
        TeamMember.objects.bulk_create([TeamMember(team=teams[0], user=user) for user in users])
        AccessRequest.objects.bulk_create([AccessRequest(repo=repo, user=user) for user in users])
        self.change("/teams", name="t0", role="reader")
        self.change("/teams/members", name="t0", user="member0", action="add")
        for client, path, data in [
            (self.member, "/requests", {}),
            (self.owner, "/teams", {"name": "extra", "role": "reader"}),
            (self.owner, "/teams/members", {"name": "t1", "user": "member1", "action": "add"}),
        ]:
            self.error(
                self.post(client, self.url + path, request_id=str(uuid4()), **data),
                413,
                "limit_exceeded",
            )
        self.change("/teams", name="t0", role="none")
        self.change("/teams/members", name="t1", user="member1", action="add")
        self.assertEqual(TeamMember.objects.count(), 1)

    def test_access_decision_rolls_back_when_audit_fails(self):
        self.publish()
        self.change("/requests", self.member)
        decision = {"user": "alex", "decision": "approve", "request_id": str(uuid4())}
        with patch("hosting.membership.log", side_effect=OperationalError):
            self.error(
                self.post(self.owner, self.url + "/requests/decision", **decision),
                503,
                "service_unavailable",
            )
        self.assertEqual(AccessRequest.objects.count(), 1)
        self.assertFalse(Grant.objects.exists())
        self.change("/requests/decision", **decision)
        self.assertFalse(AccessRequest.objects.exists())
        self.assertEqual(self.member.get(self.url).json()["role"], "reader")
