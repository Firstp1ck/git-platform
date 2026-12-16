"""M7i1: the OIDC issuer, its signing key file, rotation command, discovery and JWKS."""

import base64
import json
import os
import tempfile
import threading
from io import StringIO
from pathlib import Path
from unittest import mock

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, override_settings

from hosting.actions import keyfile, oidc, secret_store
from hosting.errors import Problem

ORIGIN = "https://git.example"
HOST = "git.example"


def _b64decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify(token, jwks):
    """A minimal local verifier: RS256 signature against the published key named by `kid`."""
    header_b64, claims_b64, signature_b64 = token.split(".")
    header = json.loads(_b64decode(header_b64))
    assert header["alg"] == "RS256"
    jwk = next(k for k in jwks["keys"] if k["kid"] == header["kid"])
    public = rsa.RSAPublicNumbers(
        int.from_bytes(_b64decode(jwk["e"]), "big"), int.from_bytes(_b64decode(jwk["n"]), "big")
    ).public_key()
    public.verify(
        _b64decode(signature_b64), f"{header_b64}.{claims_b64}".encode(), padding.PKCS1v15(), hashes.SHA256()
    )
    return json.loads(_b64decode(claims_b64))


@override_settings(HTTPS_ORIGIN=ORIGIN, ALLOWED_HOSTS=[HOST])
class OidcKeyTests(SimpleTestCase):
    def setUp(self):
        self.key_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key_file = self.key_dir / "oidc-keys.json"
        self.enterContext(override_settings(ACTIONS_OIDC_KEYS=str(self.key_file)))

    def command(self, *args):
        out = StringIO()
        call_command("actions_oidc", *args, stdout=out)
        return json.loads(out.getvalue())

    def get(self, path):
        return self.client.get(path, HTTP_HOST=HOST)

    def jwks(self):
        resp = self.get("/_actions/oidc/jwks")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()

    def test_discovery_names_this_installation_only(self):
        self.command("add", "k1")
        resp = self.get("/_actions/oidc/.well-known/openid-configuration")
        self.assertEqual(resp.status_code, 200, resp.content)
        doc = resp.json()
        self.assertEqual(doc["issuer"], f"{ORIGIN}/_actions/oidc")
        self.assertEqual(doc["jwks_uri"], f"{ORIGIN}/_actions/oidc/jwks")
        self.assertEqual(doc["id_token_signing_alg_values_supported"], ["RS256"])
        self.assertIn("repository_id", doc["claims_supported"])
        self.assertNotIn("github.com", resp.content.decode())
        self.assertEqual(self.client.post("/_actions/oidc/jwks", HTTP_HOST=HOST).status_code, 405)

    def test_without_an_origin_or_key_file_nothing_is_served(self):
        with override_settings(HTTPS_ORIGIN=None, ALLOWED_HOSTS=["testserver"]):
            for path in ("/_actions/oidc/.well-known/openid-configuration", "/_actions/oidc/jwks"):
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 503, path)
                self.assertEqual(resp.json()["code"], "actions_oidc_unconfigured")
        # Review round 1 (Sol, at 340f6fc): discovery is served only when JWKS is, so it never
        # names an issuer whose keys cannot be fetched.
        paths = ("/_actions/oidc/.well-known/openid-configuration", "/_actions/oidc/jwks")
        for path in paths:
            resp = self.get(path)
            self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_key_file"), path)
        with override_settings(ACTIONS_OIDC_KEYS=""):
            for path in paths:
                resp = self.get(path)
                self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_unconfigured"), path)
        self.key_file.write_text("{not json")
        self.key_file.chmod(0o600)
        for path in paths:
            resp = self.get(path)
            self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_key_file"), path)

    def test_rotation_publishes_a_key_before_it_signs_and_after_it_stops(self):
        self.assertEqual(self.command("add", "k1"), {"added": "k1", "active": "k1"})
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        first = self.jwks()
        self.assertEqual([k["kid"] for k in first["keys"]], ["k1"])
        self.assertEqual({k for k in first["keys"][0]}, {"kty", "kid", "use", "alg", "n", "e"})
        old_token = oidc.sign(oidc.load_keys(), {"sub": "a"})

        self.assertEqual(self.command("add", "k2"), {"added": "k2", "active": "k1"})
        self.assertEqual(oidc.load_keys().active, "k1")
        both = self.jwks()
        self.assertEqual([k["kid"] for k in both["keys"]], ["k1", "k2"])
        self.assertEqual(self.command("activate", "k2"), {"activate": "k2", "active": "k2"})
        new_token = oidc.sign(oidc.load_keys(), {"sub": "b"})
        self.assertEqual(verify(old_token, self.jwks()), {"sub": "a"})
        self.assertEqual(verify(new_token, self.jwks()), {"sub": "b"})

        status = self.command("status")
        self.assertEqual(status["active"], "k2")
        self.assertEqual([k["kid"] for k in status["keys"]], ["k1", "k2"])
        self.assertNotIn("PRIVATE", json.dumps(status))
        for args, message in (
            (("remove", "k2"), "active key"),
            (("add", "k1"), "already exists"),
            (("activate", "nope"), "not in the key file"),
            (("add", "Bad_ID"), "key ID"),
        ):
            with self.subTest(args=args), self.assertRaisesMessage(CommandError, message):
                self.command(*args)

        self.assertEqual(self.command("remove", "k1"), {"remove": "k1", "active": "k2"})
        remaining = self.jwks()
        self.assertEqual([k["kid"] for k in remaining["keys"]], ["k2"])
        with self.assertRaises(StopIteration):
            verify(old_token, remaining)
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        # No temporary file is left behind; the lock file stays for the next command.
        self.assertEqual(sorted(p.name for p in self.key_dir.iterdir()), [".oidc-keys.json.lock", "oidc-keys.json"])

    def test_a_tampered_token_fails_verification(self):
        self.command("add", "k1")
        token = oidc.sign(oidc.load_keys(), {"sub": "repo:o/r:ref:refs/heads/main"})
        header, claims, signature = token.split(".")
        forged = base64.urlsafe_b64encode(b'{"sub":"repo:o/r:ref:refs/heads/evil"}').rstrip(b"=").decode()
        with self.assertRaises(InvalidSignature):
            verify(f"{header}.{forged}.{signature}", self.jwks())

    def test_the_key_file_count_is_bounded(self):
        for kid in ("a", "b", "c", "d"):
            self.command("add", kid)
        with self.assertRaisesMessage(CommandError, "at most 4 keys"):
            self.command("add", "e")

    def test_unsafe_or_malformed_key_files_are_refused(self):
        weak = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        curve = ec.generate_private_key(ec.SECP256R1())

        def pem(key, fmt=serialization.PrivateFormat.PKCS8):
            return key.private_bytes(serialization.Encoding.PEM, fmt, serialization.NoEncryption()).decode()

        good = oidc.new_key_pem()
        cases = {
            "group readable": ({"active": "k", "keys": {"k": good}}, 0o640),
            "2048-bit": ({"active": "k", "keys": {"k": pem(weak)}}, 0o600),
            "not RSA": ({"active": "k", "keys": {"k": pem(curve)}}, 0o600),
            "PKCS#1": ({"active": "k", "keys": {"k": pem(oidc.parse_key(good), serialization.PrivateFormat.TraditionalOpenSSL)}}, 0o600),
            "public key": ({"active": "k", "keys": {"k": weak.public_key().public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()}}, 0o600),
            "active missing": ({"active": "x", "keys": {"k": good}}, 0o600),
            "extra member": ({"active": "k", "keys": {"k": good}, "more": 1}, 0o600),
        }
        for label, (data, mode) in cases.items():
            with self.subTest(label):
                self.key_file.write_text(json.dumps(data))
                self.key_file.chmod(mode)
                resp = self.get("/_actions/oidc/jwks")
                self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_key_file"))
                self.assertNotIn("PRIVATE", resp.content.decode())
                with self.assertRaises(CommandError):
                    self.command("status")
        inside = Path(settings.DATA) / "oidc-keys.json"
        with override_settings(ACTIONS_OIDC_KEYS=str(inside)), self.assertRaisesMessage(CommandError, "outside the data"):
            self.command("add", "k1")
        self.assertFalse(inside.exists())

    def test_a_symlinked_key_file_is_refused(self):
        self.command("add", "k1")
        link = self.key_dir / "link.json"
        os.symlink(self.key_file, link)
        with override_settings(ACTIONS_OIDC_KEYS=str(link)):
            resp = self.get("/_actions/oidc/jwks")
            self.assertEqual((resp.status_code, resp.json()["code"]), (503, "actions_oidc_key_file"))

    def test_concurrent_commands_apply_one_after_another(self):
        """Review round 1 (Sol, at 340f6fc): a command that read the file before another one wrote
        it must not write its stale copy back. `add k3` pauses after its read, under the lock."""
        self.command("add", "k1")
        self.command("add", "k2")
        reading, release = threading.Event(), threading.Event()
        real_new_key = oidc.new_key_pem
        results, errors = {}, []

        def slow_new_key():
            reading.set()
            if not release.wait(10):
                raise AssertionError("never released")
            return real_new_key()

        def run(name, *args):
            try:
                results[name] = self.command(*args)
            except BaseException as error:  # reported on the main thread
                errors.append(error)

        with mock.patch.object(oidc, "new_key_pem", slow_new_key):
            adder = threading.Thread(target=run, args=("add", "add", "k3"))
            adder.start()
            self.assertTrue(reading.wait(10))
            activator = threading.Thread(target=run, args=("activate", "activate", "k2"))
            activator.start()
            activator.join(0.5)
            self.assertTrue(activator.is_alive(), "activate did not wait for the lock")
            release.set()
            adder.join(10)
            activator.join(10)
        self.assertFalse(adder.is_alive() or activator.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(results, {"add": {"added": "k3", "active": "k1"}, "activate": {"activate": "k2", "active": "k2"}})
        keys = oidc.load_keys()
        self.assertEqual((keys.active, sorted(keys.keys)), ("k2", ["k1", "k2", "k3"]))

    def test_a_held_lock_times_out_and_changes_nothing(self):
        self.command("add", "k1")
        before = self.key_file.read_bytes()
        with keyfile.locked(self.key_file), mock.patch.object(keyfile, "LOCK_SECONDS", 0.2):
            with self.assertRaisesMessage(CommandError, "held the key file lock"):
                self.command("add", "k2")
        self.assertEqual(self.key_file.read_bytes(), before)

    def test_write_failures_name_no_path(self):
        """Review round 1 (Sol, at 340f6fc): writer errors become path-free command errors that say
        whether the new file may already be in place."""
        missing = self.key_dir / "missing-parent-dir" / "keys.json"
        with override_settings(ACTIONS_OIDC_KEYS=str(missing)):
            with self.assertRaises(CommandError) as raised:
                self.command("add", "k1")
        self.assertNotIn(str(self.key_dir), str(raised.exception))
        self.assertNotIn("missing-parent-dir", str(raised.exception))

        self.command("add", "k1")
        with mock.patch.object(keyfile.tempfile, "mkstemp", side_effect=OSError(f"denied {self.key_file}")):
            with self.assertRaisesMessage(CommandError, "The key file is unchanged.") as raised:
                self.command("add", "k2")
        self.assertNotIn(str(self.key_dir), str(raised.exception))
        with mock.patch.object(keyfile, "_sync_directory", side_effect=OSError(f"io {self.key_dir}")):
            with self.assertRaisesMessage(CommandError, "run status before retrying") as raised:
                self.command("add", "k2")
        self.assertNotIn(str(self.key_dir), str(raised.exception))
        self.assertEqual(sorted(oidc.load_keys().keys), ["k1", "k2"])
        self.assertFalse([p for p in self.key_dir.iterdir() if p.name.startswith(".oidc-keys.json.") and p.suffix != ".lock"])

    def test_each_reader_names_its_own_value_form(self):
        """Review round 1 (Sol, at 340f6fc): the shared reader keeps the secret store's message."""
        bad = self.key_dir / "bad.json"
        bad.write_text(json.dumps({"active": "k", "keys": {"k": 1}}))
        bad.chmod(0o600)
        with override_settings(ACTIONS_SECRET_KEYS=str(bad)), self.assertRaises(Problem) as raised:
            secret_store.load_keys()
        self.assertEqual(raised.exception.detail, "Key IDs hold 1 to 32 of a-z, 0-9 and -; keys are base64 strings.")
        with override_settings(ACTIONS_OIDC_KEYS=str(bad)), self.assertRaises(Problem) as raised:
            oidc.load_keys()
        self.assertEqual(raised.exception.detail, "Key IDs hold 1 to 32 of a-z, 0-9 and -; keys are PEM strings.")
