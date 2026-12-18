"""Drive gp through Django's test client with the existing disposable secret store."""

import hashlib
import io
import json
import os
import secrets
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from hosting.actions import secret_store
from hosting.models import ActionEnvironmentSecret, ActionSecret, Audit, Receipt, Token

from .test_actions_cli_contract import ROOT
from .test_actions_m7_secrets import SecretCase
from .test_reviews import key


class SecretCommands(SecretCase):
    def setUp(self):
        super().setUp()
        self.marker = secrets.token_hex(24)
        self.original = f"  {self.marker}\r\nü\n"
        self.later = secrets.token_hex(24)
        self.write_keys("temporary", {"temporary": os.urandom(32)})

    def command(
        self,
        verb,
        version=None,
        *,
        request_id=None,
        value="",
        scoped=False,
        member=False,
        lose=False,
        revoke=False,
        identity_denied=False,
        code=0,
        name="dEpLoY",
    ):
        with patch.object(sys, "path", [str(ROOT / "cli"), *sys.path]):
            import gp
            import gp_http

        client = self.member if member else self.owner
        token = client.defaults["HTTP_AUTHORIZATION"].split()[1]
        argv = ["--json", "actions", "secret", verb, str(self.repo["id"])]
        if scoped:
            argv.extend(["--environment", "ProDuction"])
        if verb != "list":
            argv.extend(
                [
                    name,
                    "--version",
                    str(version),
                    "--confirm-account",
                    "alex" if member else "lab",
                    "--value-stdin" if verb == "set" else "--confirm",
                ]
            )
        if request_id:
            argv.extend(["--request-id", request_id])
        posts = []

        def exchange(origin, credential, path, body, action, **kwargs):
            self.assertTrue(credential == token)
            if body is None:
                response = client.get(path)
            else:
                if revoke:
                    Token.objects.filter(user__username="lab").delete()
                posts.append(path)
                response = client.post(path, body, content_type="application/json")
                if lose:
                    self.assertEqual(response.status_code, 200)
                    raise ConnectionResetError
            return response.status_code, response.json()

        stream = io.TextIOWrapper(io.BytesIO(value.encode()))
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.dict(os.environ, {"GIT_PLATFORM_TOKEN": token}, clear=True),
            patch.object(sys, "stdin", stream),
            patch.object(gp_http, "exchange", exchange),
            patch.object(gp, "exchange", exchange),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            result = gp.main(argv)
        self.assertEqual(result, code)
        self.assertEqual(len(posts), int(verb != "list" and not identity_denied))
        if identity_denied:
            self.assertEqual(stream.buffer.tell(), 0)
        output = out.getvalue() + err.getvalue()
        for needle in (self.marker, self.later, token, hashlib.sha256(value.encode()).hexdigest()):
            self.assertFalse(needle in output, "Protected command output check failed")
        if code:
            self.assertFalse(out.getvalue())
            return json.loads(err.getvalue().splitlines()[-1])
        return json.loads(out.getvalue())

    def test_both_scopes_replay_after_replacement_and_deletion(self):
        for scoped, model in ((False, ActionSecret), (True, ActionEnvironmentSecret)):
            version = self.environment() if scoped else 0
            request_id = key()
            create = dict(scoped=scoped, request_id=request_id, version=version)
            lost = self.command("set", value=self.original, lose=True, code=3, **create)
            self.assertEqual(lost["request_id"], request_id)
            row = model.objects.get()
            self.assertTrue(secret_store.decrypt(self.keys(), row) == self.original)
            self.assertFalse(self.marker.encode() in bytes(row.ciphertext))
            receipt = Receipt.objects.get(request_id=request_id)
            expected = {"name": "DEPLOY", "version": row.version}
            if scoped:
                expected["environment"] = "production"
            self.assertTrue(receipt.response == expected)
            self.assertTrue(receipt.endpoint.endswith("/secrets/dEpLoY"))
            if scoped:
                self.assertTrue("/environments/ProDuction/" in receipt.endpoint)
            listing = self.command("list", scoped=scoped, member=True)
            self.assertEqual(len(listing["items"]), 1)
            self.assertEqual(listing["items"][0]["version"], row.version)
            if scoped:
                self.assertEqual(listing["version"], row.version)
            update = self.command("set", row.version, scoped=scoped, value=self.later)
            self.assertGreater(update["version"], row.version)
            for name, value in (("DEPLOY", self.original), ("dEpLoY", self.later)):
                error = self.command("set", name=name, value=value, code=1, **create)
                self.assertEqual(error["code"], "request_id_conflict")
                self.assertTrue("Outcome unknown" in error["detail"])
            self.assertTrue(self.command("set", value=self.original, **create) == expected)
            self.assertTrue(secret_store.decrypt(self.keys(), model.objects.get()) == self.later)
            delete = dict(scoped=scoped, version=update["version"], request_id=key())
            removed = self.command("delete", **delete)
            self.assertTrue(removed["deleted"])
            self.assertFalse(model.objects.exists())
            self.command("set", removed.get("version", 0), scoped=scoped, value=self.later)
            self.assertTrue(self.command("delete", **delete) == removed)
            self.assertTrue(secret_store.decrypt(self.keys(), model.objects.get()) == self.later)
        audit = Audit.objects.filter(action__contains="secret")
        self.assertEqual(audit.count(), 8)
        dump = self.dump()
        for value in (self.marker, self.later):
            self.assertFalse(value in dump or value.encode().hex().upper() in dump)

    def test_membership_and_authority_checked_again_on_replay(self):
        for scoped in (False, True):
            version = self.environment() if scoped else 0
            denied = self.command(
                "set", version, value=self.original, scoped=scoped, member=True, code=1
            )
            self.assertEqual(denied["status"], 403)
        request_id = key()
        args = dict(version=0, request_id=request_id, value=self.original)
        self.command("set", **args)
        denied = self.command("set", **args, revoke=True, code=1)
        self.assertEqual(denied["status"], 401)
        self.assertTrue("Outcome unknown" in denied["detail"])
        self.assertEqual(Audit.objects.filter(action__contains="secret").count(), 1)

    def test_revoked_account_before_retry_cannot_settle_an_earlier_save(self):
        request_id = key()
        args = dict(version=0, request_id=request_id, value=self.original)
        lost = self.command("set", **args, lose=True, code=3)
        self.assertEqual(lost["request_id"], request_id)
        Token.objects.filter(user__username="lab").delete()
        refused = self.command("set", **args, identity_denied=True, code=1)
        self.assertEqual(refused["status"], 401)
        self.assertEqual(refused["request_id"], request_id)
        self.assertIn("Outcome unknown", refused["detail"])
        self.assertTrue(
            secret_store.decrypt(self.keys(), ActionSecret.objects.get()) == self.original
        )
        self.assertEqual(Audit.objects.filter(action__contains="secret").count(), 1)
