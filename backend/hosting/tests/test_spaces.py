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
