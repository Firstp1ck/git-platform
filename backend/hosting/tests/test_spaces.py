import base64
import hashlib
import json
from uuid import uuid4

from django.test import override_settings

from hosting.models import SpaceToken

from .base import BackendCase
from .test_accounts import sign_in


def key():
    return str(uuid4())


@override_settings(HYBRID_ENABLED=True)
class SpaceTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.change("mode", mode="hybrid", name="lab/relay", seal="")
        self.sid = self.change("create", name="Editorial", base="")
        self.space = self.url + "/spaces/" + self.sid

    def preview(self, action, sid="", client=None, **values):
        return self.post(
            client or self.owner,
            self.url + "/space-preview",
            action=action,
            space=sid,
            input=json.dumps(values),
        )

    def change(self, action, sid="", client=None, **values):
        plan = self.preview(action, sid, client, **values)
        self.assertEqual(plan.status_code, 200, plan.content)
        data = dict(plan=plan.json()["plan"], sha256=plan.json()["sha256"], request_id=key())
        for _ in range(2):
            result = self.post(client or self.owner, self.url + "/space-confirm", **data)
            self.assertEqual(result.status_code, 200, result.content)
        return result.json()["space"]

    def version(self):
        return str(self.owner.get(self.space).json()["version"])

    def issue(self, user="alex", scope="write"):
        return self.post(
            sign_in(user),
            self.space + "/tokens",
            password="local-test",
            scope=scope,
            version=self.version(),
            issuance_id=key(),
        ).json()

    def test_upload_copy_and_removal(self):
        self.error(self.member.get(self.space), 404, "not_found")
        self.change("invite", self.sid, user="alex", team="", role="contributor")
        upload = {
            "size": "3",
            "filename": "guide",
            "sha256": hashlib.sha256(b"abc").hexdigest(),
            "request_id": key(),
            "version": self.version(),
        }
        header = base64.urlsafe_b64encode(json.dumps(upload).encode()).decode().rstrip("=")

        def send():
            return self.member.post(
                self.space + "/files",
                b"abc",
                content_type="application/octet-stream",
                HTTP_X_UPLOAD_METADATA=header,
            )

        self.assertEqual(send().json(), {"id": 1})
        target = self.change("create", name="Files", base="")
        self.change("copy", self.sid, file_id="1", destination=target)
        content = "/files/1/content"
        self.assertEqual(self.member.get(self.space + content).content, b"abc")
        self.change("remove", self.sid, user="alex")
        self.error(send(), 404, "not_found")
        self.error(self.member.get(self.space + content), 404, "not_found")
        self.assertEqual(
            self.post(
                self.owner,
                self.space + "/files/1/withdraw",
                request_id=key(),
                version=self.version(),
            ).status_code,
            200,
        )
        self.error(self.owner.get(self.space + content), 410, "file_removed")
        self.assertEqual(self.owner.get(self.url + "/spaces/" + target + content).content, b"abc")

    def test_credential_and_reviewer(self):
        self.change("invite", self.sid, user="alex", team="", role="contributor")
        issued = self.issue()
        self.assertRegex(issued["token"], r"^spc_[A-Za-z0-9_-]{43}$")
        self.change("invite", self.sid, user="alex", team="", role="reviewer")
        self.assertTrue(SpaceToken.objects.get().revoked)
        self.assertEqual(self.issue()["code"], "forbidden")
        self.error(self.member.get(self.space + "/audit"), 403, "forbidden")

    def test_seal_exit(self):
        self.change("invite", self.sid, user="alex", team="", role="viewer")
        self.error(
            self.preview("mode", mode="public", name="lab/relay", seal=""), 400, "invalid_input"
        )
        self.change("mode", mode="public", name="lab/relay", seal=self.sid)
        self.error(self.owner.get(self.space), 404, "not_found")
        self.change("mode", mode="hybrid", name="lab/relay", seal="")
        self.change("restore", self.sid)
        self.error(self.member.get(self.space), 404, "not_found")

    def test_team_lifetime_and_independent_management(self):
        def project(path, **data):
            response = self.post(self.owner, self.url + path, request_id=key(), **data)
            self.assertEqual(response.status_code, 200, response.content)

        project("/teams", name="group", role="writer")
        project("/teams/members", name="group", user="alex", action="add")
        self.assertEqual(self.member.get(self.url + "/spaces").json(), {"items": []})
        self.change("delegate", user="alex", enabled=True)
        self.change("invite", self.sid, user="", team="group", role="contributor")
        self.change("invite", self.sid, user="alex", team="", role="viewer")
        self.change("invite", self.sid, user="alex", team="", role="manager")
        self.assertEqual(self.member.get(self.space).json()["role"], "manager")
        self.issue()
        project("/teams/members", name="group", user="alex", action="remove")
        self.assertEqual(self.member.get(self.space).json()["role"], "viewer")
        self.assertTrue(SpaceToken.objects.get().revoked)
        project("/teams/members", name="group", user="alex", action="add")
        self.assertEqual(self.member.get(self.space).json()["role"], "viewer")
        self.assertFalse(self.member.get(self.url + "/mode").json()["can_create"])
        self.change("remove", self.sid, user="alex")
        self.error(self.member.get(self.space), 404, "not_found")

    def test_superseded_plan_and_credential_binding(self):
        self.change("invite", self.sid, user="alex", team="", role="contributor")
        self.issue()
        plan = self.preview("consent", self.sid, self.member, token_id="1").json()
        payload = dict(plan=plan["plan"], sha256=plan["sha256"], request_id=key())
        self.error(
            self.post(sign_in("alex"), self.url + "/space-confirm", **payload), 403, "forbidden"
        )
        self.change("invite", self.sid, user="alex", team="", role="contributor")
        self.error(
            self.post(self.member, self.url + "/space-confirm", **payload), 409, "plan_changed"
        )
        self.change("remove", self.sid, user="alex")
        self.error(self.member.get(self.url + "/space-plans/" + plan["plan"]), 404, "not_found")

    def test_management_is_strict_and_session_bound(self):
        self.error(
            self.post(
                self.owner,
                self.url + "/space-preview",
                action="create",
                space="",
                input='{"name":"foo","name":"bar","base":""}',
            ),
            400,
            "invalid_input",
        )
        self.error(
            self.post(
                self.owner,
                self.space + "/tokens",
                password="local-test",
                issuance_id=key(),
                version=self.version(),
                scope="write",
            ),
            403,
            "forbidden",
        )
        self.error(self.owner.get(self.space + "/status?branch=main"), 400, "invalid_input")
        self.error(self.preview("scope", branches=["main"], paths=["docs/*"]), 400, "invalid_input")

    def test_repository_creation_and_disabled_host(self):
        for mode in ("public", "hybrid", "private"):
            data = dict(name="repo-" + mode, mode=mode, request_id=key())
            row = self.post(self.owner, "/api/v1/repositories", **data).json()
            self.assertEqual(self.post(self.owner, "/api/v1/repositories", **data).json(), row)
            self.assertEqual(
                self.owner.get("/api/v1/repos/" + str(row["id"]) + "/mode").json()["mode"], mode
            )
        with override_settings(HYBRID_ENABLED=False):
            self.error(
                self.post(
                    self.owner,
                    "/api/v1/repositories",
                    name="hybrid",
                    mode="hybrid",
                    request_id=key(),
                ),
                409,
                "hybrid_disabled",
            )

    def test_creation_after_interrupted_rename_requires_pristine_store(self):
        from unittest.mock import patch

        from hosting.spaces import storage

        rename = storage.rename

        def interrupted(source, target):
            rename(source, target)
            raise OSError("interrupted")

        endpoint = "/api/v1/repositories"
        for index, mode in enumerate(("public", "hybrid"), start=2):
            data = dict(name="retry-" + mode, mode="private", request_id=key())
            with patch.object(storage, "rename", interrupted):
                self.error(self.post(self.owner, endpoint, **data), 503, "service_unavailable")
            path = self.root / "repos" / f"{index}.git"
            extra = path / "objects" / "extra"
            extra.write_bytes(b"unrecognized")
            data["mode"] = mode
            self.error(self.post(self.owner, endpoint, **data), 503, "service_unavailable")
            self.assertEqual(extra.read_bytes(), b"unrecognized")
            extra.unlink()
            self.assertEqual(self.post(self.owner, endpoint, **data).json(), {"id": index})
            self.assertEqual(path.exists(), mode == "public")

    def test_resume_transition_after_rename(self):
        from unittest.mock import patch

        from django.core.management import call_command

        from hosting.models import RepositoryMode
        from hosting.spaces import modes

        plan = self.preview("mode", mode="private", name="lab/relay", seal=self.sid).json()
        confirmation = dict(plan=plan["plan"], sha256=plan["sha256"], request_id=key())
        with patch.object(modes.membership, "log", side_effect=OSError("disk full")):
            self.error(
                self.post(self.owner, self.url + "/space-confirm", **confirmation),
                503,
                "service_unavailable",
            )
        self.assertTrue(self.bare.exists())
        self.assertIsNotNone(RepositoryMode.objects.get().move)
        self.error(self.owner.get(self.url), 503, "service_unavailable")
        call_command("reconcile_spaces", 1)
        call_command("reconcile_spaces", 1)
        self.assertEqual(
            self.post(self.owner, self.url + "/space-confirm", **confirmation).json(),
            {"ok": True, "space": None},
        )
        self.assertEqual(self.owner.get(self.url + "/mode").json()["mode"], "private")

    def test_delegation_grant_lifetime_and_separate_targets(self):
        from django.core.management import call_command

        call_command("grant", "lab/relay", "alex", "writer")
        self.change("delegate", user="alex", enabled=True)
        self.error(self.member.get(self.space), 404, "not_found")
        other = self.change("create", client=self.member, name="Assigned", base="")
        url = self.url + "/spaces/" + other
        self.assertEqual(self.member.get(url).json()["role"], "manager")
        self.error(
            self.preview("publisher", other, self.member, user="alex", base="main", enabled=True),
            403,
            "forbidden",
        )
        call_command("revoke", "lab/relay", "alex")
        call_command("grant", "lab/relay", "alex", "writer")
        self.error(self.member.get(url), 404, "not_found")
        self.assertEqual(self.owner.get(url).json()["role"], "owner")

    def test_loss_during_transfer_and_token_recovery(self):
        from unittest.mock import patch

        from hosting import credentials, files
        from hosting.models import SpaceFile

        self.change("invite", self.sid, user="alex", team="", role="contributor")
        token = self.issue()
        self.assertTrue(token["token"].startswith("spc_"))
        credentials.revoke_all(SpaceToken.objects.get().user)
        self.assertTrue(SpaceToken.objects.get().revoked)
        client = sign_in("alex")
        upload = dict(
            size="3",
            filename="data",
            sha256=hashlib.sha256(b"abc").hexdigest(),
            version=self.version(),
            request_id=key(),
        )
        header = base64.urlsafe_b64encode(json.dumps(upload).encode()).decode().rstrip("=")
        receive = files.receive

        def revoke_after_read(*args):
            result = receive(*args)
            self.change("remove", self.sid, user="alex")
            return result

        with patch.object(files, "receive", revoke_after_read):
            self.error(
                client.post(
                    self.space + "/files",
                    b"abc",
                    content_type="application/octet-stream",
                    HTTP_X_UPLOAD_METADATA=header,
                ),
                404,
                "not_found",
            )
        self.assertFalse(SpaceFile.objects.exists())

    def test_SQL_blocks_cross_space_review_and_credential_replacement(self):
        from django.db import IntegrityError, transaction

        from hosting.models import SpaceComment, SpacePull

        self.change("invite", self.sid, user="alex", team="", role="contributor")
        self.issue()
        token = SpaceToken.objects.get()
        other = self.change("create", name="Other", base="")
        pull = SpacePull.objects.create(
            space_id=self.sid,
            number=1,
            title="Review",
            body="",
            base="main",
            head="feature",
            author=token.user,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SpaceComment.objects.create(
                space_id=other,
                pull=pull,
                number=1,
                author=token.user,
                body="x",
                generation=1,
                base_oid="1" * 40,
                head_oid="2" * 40,
                action="comment",
            )
        with self.assertRaises(IntegrityError), transaction.atomic():
            SpaceToken.objects.filter(pk=token.pk).update(digest="0" * 64)
        SpaceToken.objects.filter(pk=token.pk).update(revoked=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            SpaceToken.objects.filter(pk=token.pk).update(revoked=False)

    def test_error_logs_omit_private_path(self):
        from unittest.mock import patch

        from hosting.errors import Unavailable

        with (
            self.assertLogs("django.request", level="ERROR") as logs,
            patch("hosting.spaces.views.access.members", side_effect=Unavailable("Storage")),
        ):
            self.error(self.owner.get(self.space), 503, "service_unavailable")
        self.assertNotIn(self.sid, str(logs.output))
        self.assertIn("503", str(logs.output))
