"""M7i3: a relying party that trusts only discovery and JWKS fetched over local HTTPS.

The verifier here is configured the way a cloud provider or deployment receiver would be: it knows
the issuer URL, the JWKS location it allows, the CA of the issuer's TLS certificate, its audience
and the exact job it expects. It never reads the key file or calls the issuer's signing helpers.
The issuer is the real Django application served over TLS on an ephemeral loopback port.
"""

import base64
import datetime
import http.client
import json
import socket
import ssl
import subprocess
import tempfile
import threading
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.core.handlers.wsgi import WSGIHandler
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from hosting.actions import grants, oidc
from hosting.models import ActionAttempt, ActionGrant, ActionJob

from .test_actions_m7_environments import WORKFLOW_PATH, EnvironmentRunCase
from .test_reviews import key

HOSTNAME = "issuer.test"
TOKEN_PATH = "/_actions/runtime/idtoken"
IO_SECONDS = 5
MAX_LIFETIME = 300
REQUIRED = (
    "sub", "repository_id", "repository_owner_id", "job_id", "job",
    "run_id", "run_attempt", "workflow_ref", "job_workflow_ref",
)

MATRIX_WORKFLOW = """name: Identity
on:
  workflow_dispatch:
jobs:
  deploy:
    environment: production
    permissions:
      id-token: write
      contents: read
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        region: [east, west]
    steps:
      - run: echo deploy
"""

CALLER = """name: Call
on:
  workflow_dispatch:
permissions:
  id-token: write
  contents: read
jobs:
  call:
    uses: ./.github/workflows/reusable.yml
"""

CALLED = """name: Reusable
on:
  workflow_call:
jobs:
  inner:
    runs-on: ubuntu-latest
    permissions:
      id-token: write
      contents: read
    steps:
      - run: echo inner
"""


class Rejected(Exception):
    """The verifier refused a token or the issuer's metadata; `args[0]` names the failed check."""


def _b64decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _b64encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Verifier:
    """A minimal OIDC relying party with independent expectations.

    `resolve` pins hostnames to loopback addresses; TLS still verifies the certificate for the
    hostname, so the verifier trusts the issuer by name and CA, not by address.
    """

    def __init__(self, *, issuer, jwks_uri, audience, tls, resolve):
        self.issuer, self.jwks_uri, self.audience = issuer, jwks_uri, audience
        self.tls, self.resolve = tls, resolve
        self.keys = {}
        self.fetches = 0

    def _get(self, url):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.username or parts.hostname not in self.resolve:
            raise Rejected("location")
        port = parts.port or 443
        conn = http.client.HTTPSConnection(parts.hostname, port, timeout=IO_SECONDS, context=self.tls)
        raw = socket.create_connection((self.resolve[parts.hostname], port), timeout=IO_SECONDS)
        try:
            conn.sock = self.tls.wrap_socket(raw, server_hostname=parts.hostname)
        except BaseException:
            raw.close()
            raise
        try:
            conn.request("GET", parts.path + (f"?{parts.query}" if parts.query else ""))
            response = conn.getresponse()
            body = response.read(65536 + 1)
        finally:
            conn.close()
        self.fetches += 1
        if response.status != 200 or len(body) > 65536:
            raise Rejected("metadata")
        if response.getheader("Content-Type", "").split(";")[0] != "application/json":
            raise Rejected("metadata")
        return json.loads(body)

    def discover(self):
        """Fetch discovery, accept it only for the configured issuer and JWKS location, then load keys."""
        doc = self._get(self.issuer + "/.well-known/openid-configuration")
        if doc.get("issuer") != self.issuer:
            raise Rejected("issuer")
        if doc.get("jwks_uri") != self.jwks_uri:
            raise Rejected("jwks_uri")
        if "RS256" not in doc.get("id_token_signing_alg_values_supported", []):
            raise Rejected("algorithm")
        self.refresh()
        return doc

    def refresh(self):
        doc = self._get(self.jwks_uri)
        keys = {}
        for jwk in doc.get("keys", []):
            if (jwk.get("kty"), jwk.get("alg"), jwk.get("use")) != ("RSA", "RS256", "sig"):
                continue
            numbers = rsa.RSAPublicNumbers(
                int.from_bytes(_b64decode(jwk["e"]), "big"), int.from_bytes(_b64decode(jwk["n"]), "big")
            )
            keys[jwk["kid"]] = numbers.public_key()
        self.keys = keys

    def verify(self, token, *, now, **expected):
        """The claims of `token` when every check passes at time `now`; raises Rejected otherwise."""
        missing = set(REQUIRED) - set(expected)
        if missing:
            raise TypeError(f"a verifier must pin {sorted(missing)}")
        try:
            header_b64, claims_b64, signature_b64 = token.split(".")
            header = json.loads(_b64decode(header_b64))
        except ValueError:
            raise Rejected("format") from None
        if header.get("alg") != "RS256" or header.get("typ") != "JWT":
            raise Rejected("algorithm")
        kid = header.get("kid")
        if kid not in self.keys:
            self.refresh()
        if kid not in self.keys:
            raise Rejected("unknown key")
        try:
            self.keys[kid].verify(
                _b64decode(signature_b64),
                f"{header_b64}.{claims_b64}".encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except InvalidSignature:
            raise Rejected("signature") from None
        claims = json.loads(_b64decode(claims_b64))
        if claims.get("iss") != self.issuer:
            raise Rejected("iss")
        if claims.get("aud") != self.audience:
            raise Rejected("aud")
        for name, value in expected.items():
            if claims.get(name) != value:
                raise Rejected(name)
        iat, nbf, exp = (claims.get(name) for name in ("iat", "nbf", "exp"))
        if not all(type(value) is int for value in (iat, nbf, exp)) or exp - iat > MAX_LIFETIME:
            raise Rejected("lifetime")
        if now < nbf or now < iat:
            raise Rejected("not yet valid")
        if now >= exp:
            raise Rejected("expired")
        return claims


class _Handler(WSGIRequestHandler):
    def setup(self):
        # The handshake is deferred until the connection has a deadline.
        self.request.settimeout(IO_SECONDS)
        self.request.do_handshake()
        super().setup()

    def log_message(self, *args):
        pass


class _Server(WSGIServer):
    def handle_error(self, request, client_address):
        self.errors.append(client_address)


class LoopbackIssuer:
    """The real Django application behind TLS on 127.0.0.1 and an ephemeral port, for one test."""

    def __init__(self, test, root):
        cert, private = root / "issuer-cert.pem", root / "issuer-key.pem"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                "-nodes", "-days", "1", "-subj", f"/CN={HOSTNAME}",
                "-addext", f"subjectAltName=DNS:{HOSTNAME}", "-out", str(cert), "-keyout", str(private),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_tls.load_cert_chain(cert, private)
        self.client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.client_tls.load_verify_locations(cafile=str(cert))
        self.httpd = _Server(("127.0.0.1", 0), _Handler)
        self.httpd.errors = []
        self.httpd.set_app(WSGIHandler())
        self.httpd.socket = server_tls.wrap_socket(
            self.httpd.socket, server_side=True, do_handshake_on_connect=False
        )
        self.port = self.httpd.server_address[1]
        self.origin = f"https://{HOSTNAME}:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05})
        self.thread.start()
        test.addCleanup(self.close, test)

    def close(self, test):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(IO_SECONDS)
        test.assertFalse(self.thread.is_alive(), "the loopback issuer did not stop")

    def online(self):
        """While open, the installation names this origin, so its routes and tokens use it."""
        return override_settings(HTTPS_ORIGIN=self.origin, ALLOWED_HOSTS=[HOSTNAME])

    def verifier(self, *, issuer=None, jwks_uri=None, audience=None, owner="lab"):
        issuer = issuer or f"https://{HOSTNAME}:{self.port}/_actions/oidc"
        return Verifier(
            issuer=issuer,
            jwks_uri=jwks_uri or f"https://{HOSTNAME}:{self.port}/_actions/oidc/jwks",
            audience=audience or f"https://{HOSTNAME}:{self.port}/{owner}",
            tls=self.client_tls,
            resolve={HOSTNAME: "127.0.0.1"},
        )


class VerifierCase(EnvironmentRunCase):
    workflow = MATRIX_WORKFLOW

    def setUp(self):
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(ACTIONS_OIDC_KEYS=str(root / "oidc-keys.json")))
        self.keys("add", "k1")
        self.issuer = LoopbackIssuer(self, root)
        self.issued_at = timezone.now().replace(microsecond=0)
        self.now = int(self.issued_at.timestamp())
        self.slug = f"{self.repo_row.owner.username}/{self.repo_row.name}"
        self.permit_ids = {}

    def keys(self, *args):
        call_command("actions_oidc", *args, stdout=StringIO())

    def dispatch_run(self, policy=None):
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.dispatch((policy or self.policy)["id"], ref=self.commit)
        self.assertEqual(resp.status_code, 200, resp.content)
        return ActionAttempt.objects.get(run_id=resp.json()["id"])

    def claim(self):
        """Poll and permit one job; return (claimed, scope, its row, its oidc bearer)."""
        scope = next(self.scopes)
        with self.captureOnCommitCallbacks(execute=True):
            claimed = self.poll(self.token, scope)
            self.assertIsNotNone(claimed)
            cid = claimed["claim_id"]
            permit = self.sup_post(
                self.token, f"/api/v1/actions/supervisor/claims/{cid}/permit", {"message_id": f"{cid}-p"}
            )
        self.assertEqual(permit.status_code, 200, permit.content)
        job = ActionGrant.objects.get(claim__claim_id=cid, kind="oidc").job
        self.permit_ids[cid] = permit.json()["permit_id"]
        return claimed, scope, job, permit.json()["grants"]["oidc_token"]

    def launch(self, claimed, scope):
        """Report the job launched, as the supervisor does before its first step."""
        cid = claimed["claim_id"]
        body = {
            "sequence": 1, "message_id": f"{cid}-1", "kind": "launch_ack", "job_digest": claimed["job_digest"],
            "machine_id": "m-durable", "scope_id": scope, "payload": {"permit_id": self.permit_ids[cid]},
        }
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.sup_post(self.token, f"/api/v1/actions/supervisor/claims/{cid}/observe", body)
        self.assertEqual(resp.status_code, 200, resp.content)

    def ask(self, bearer, at=None):
        """Ask the real token endpoint as a job would, with issuance pinned to `at`."""
        clock = SimpleNamespace(now=lambda: at or self.issued_at)
        with self.issuer.online(), mock.patch.object(oidc, "timezone", clock):
            return self.client.get(
                TOKEN_PATH, {"api-version": "2.0"}, HTTP_HOST=f"{HOSTNAME}:{self.issuer.port}",
                HTTP_AUTHORIZATION=f"Bearer {bearer}",
            )

    def mint(self, bearer, at=None):
        resp = self.ask(bearer, at)
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["value"]

    def expected(self, job, *, sub=None, called=WORKFLOW_PATH):
        """What a relying party pins for `job`, built from rows and constants, not from a token.
        A dispatched run has no ref, so its workflow refs end in `@`."""
        return {
            "sub": sub or f"repo:{self.slug}:environment:production",
            "repository_id": str(self.repo_row.pk),
            "repository_owner_id": str(self.repo_row.owner_id),
            "job_id": str(job.pk),
            "job": job.job_id,
            "run_id": str(job.attempt.run_id),
            "run_attempt": str(job.attempt.attempt_number),
            "workflow_ref": f"{self.slug}/{WORKFLOW_PATH}@",
            "job_workflow_ref": f"{self.slug}/{called}@",
        }

    def verify(self, verifier, token, at, **expected):
        with self.issuer.online():
            return verifier.verify(token, now=at, **expected)

    def rejected(self, reason, verifier, token, at, **expected):
        with self.assertRaises(Rejected) as raised:
            self.verify(verifier, token, at, **expected)
        self.assertEqual(raised.exception.args[0], reason)

    def discover(self, verifier):
        with self.issuer.online():
            return verifier.discover()


class VerifierTests(VerifierCase):
    def test_discovery_rejects_a_different_issuer_before_fetching_keys(self):
        verifier = self.issuer.verifier()
        # Keep the configured HTTP host valid so discovery reaches the verifier.
        with self.issuer.online(), mock.patch.object(oidc, "issuer", return_value="https://other.test/_actions/oidc"):
            with self.assertRaisesRegex(Rejected, "^issuer$"):
                verifier.discover()
        self.assertEqual(verifier.fetches, 1)
        self.assertEqual(verifier.keys, {})

    def test_only_the_intended_job_is_accepted(self):
        self.environment()
        attempt = self.dispatch_run()
        _c, _s, east, east_bearer = self.claim()
        _c, _s, west, west_bearer = self.claim()
        self.assertEqual((east.job_id, west.job_id), ("deploy", "deploy"))
        self.assertNotEqual(east.matrix_key, west.matrix_key)
        east_token, west_token = self.mint(east_bearer), self.mint(west_bearer)

        verifier = self.issuer.verifier()
        doc = self.discover(verifier)
        self.assertIn("job_id", doc["claims_supported"])
        self.assertIn("job", doc["claims_supported"])
        east_claims = self.verify(verifier, east_token, self.now, **self.expected(east))
        west_claims = self.verify(verifier, west_token, self.now, **self.expected(west))
        # Everything but the job row's ID is shared, so only `job_id` tells the cells apart.
        shared = (east_claims.keys() | west_claims.keys()) - {"jti", "job_id"}
        self.assertEqual({k: east_claims.get(k) for k in shared}, {k: west_claims.get(k) for k in shared})
        self.assertEqual((east_claims["job"], east_claims["run_id"]), ("deploy", str(attempt.run_id)))
        self.assertEqual(east_claims["job_id"], str(east.pk))
        self.rejected("job_id", verifier, east_token, self.now, **self.expected(west))
        self.rejected("job_id", verifier, west_token, self.now, **self.expected(east))

        wrong = {
            "sub": f"repo:{self.slug}:ref:refs/heads/main",
            "repository_id": str(self.repo_row.pk + 1),
            "repository_owner_id": str(self.repo_row.owner_id + 1),
            "job": "deploy-other",
            "run_id": str(attempt.run_id + 1),
            "run_attempt": "2",
            "workflow_ref": f"{self.slug}/.github/workflows/other.yml@",
            "job_workflow_ref": f"{self.slug}/.github/workflows/reusable.yml@",
        }
        for name, value in wrong.items():
            with self.subTest(claim=name):
                self.rejected(name, verifier, east_token, self.now, **{**self.expected(east), name: value})
        with self.assertRaises(TypeError):
            verifier.verify(east_token, now=self.now, **{k: v for k, v in self.expected(east).items() if k != "job_id"})
        self.rejected("aud", self.issuer.verifier(audience="https://deploy.example"), east_token, self.now, **self.expected(east))

        # The issuer and JWKS location are the verifier's own configuration, never the metadata's.
        moved = self.issuer.verifier(jwks_uri=f"https://{HOSTNAME}:{self.issuer.port}/keys")
        with self.assertRaises(Rejected) as raised:
            self.discover(moved)
        self.assertEqual(raised.exception.args[0], "jwks_uri")
        trusting = self.issuer.verifier(issuer="https://other.test/_actions/oidc")
        trusting.keys = verifier.keys
        self.rejected("iss", trusting, east_token, self.now, **self.expected(east))
        self.assertEqual(self.issuer.httpd.errors, [])
        # A certificate for another name is refused before any metadata is read.
        renamed = self.issuer.verifier()
        renamed.resolve = {"other.test": "127.0.0.1"}
        renamed.issuer = f"https://other.test:{self.issuer.port}/_actions/oidc"
        with self.assertRaises(ssl.SSLCertVerificationError):
            self.discover(renamed)
        self.assertEqual(renamed.fetches, 0)

        # The time window: valid from issuance until one second before `exp`.
        exp = self.now + MAX_LIFETIME
        self.assertEqual(east_claims["exp"], exp)
        self.verify(verifier, east_token, exp - 1, **self.expected(east))
        self.rejected("expired", verifier, east_token, exp, **self.expected(east))
        self.rejected("not yet valid", verifier, east_token, self.now - 1, **self.expected(east))
        stale = self.mint(east_bearer, at=self.issued_at - datetime.timedelta(seconds=MAX_LIFETIME))
        self.rejected("expired", verifier, stale, self.now, **self.expected(east))

        header, claims, signature = east_token.split(".")
        forged = _b64encode(json.dumps({**east_claims, "job_id": str(west.pk)}).encode())
        self.rejected("signature", verifier, f"{header}.{forged}.{signature}", self.now, **self.expected(west))
        swapped = west_token.split(".")[2]
        self.rejected("signature", verifier, f"{header}.{claims}.{swapped}", self.now, **self.expected(east))
        unsigned = _b64encode(json.dumps({"alg": "none", "typ": "JWT", "kid": "k1"}).encode())
        self.rejected("algorithm", verifier, f"{unsigned}.{claims}.", self.now, **self.expected(east))

    def test_rotation_overlap_and_retirement(self):
        self.environment()
        self.dispatch_run()
        _c, _s, job, bearer = self.claim()
        verifier = self.issuer.verifier()
        self.discover(verifier)
        old = self.mint(bearer)

        self.keys("add", "k2")
        early = self.issuer.verifier()
        self.discover(early)
        self.assertEqual(sorted(early.keys), ["k1", "k2"])
        self.keys("activate", "k2")
        new = self.mint(bearer)
        self.assertEqual(json.loads(_b64decode(new.split(".")[0]))["kid"], "k2")
        # Across the overlap both tokens verify: the early verifier without fetching again, and the
        # verifier that only knew k1 after one refresh on the unknown key ID.
        fetched = early.fetches
        for token in (old, new):
            self.verify(early, token, self.now, **self.expected(job))
        self.assertEqual(early.fetches, fetched)
        fetched = verifier.fetches
        self.verify(verifier, new, self.now, **self.expected(job))
        self.assertEqual(verifier.fetches, fetched + 1)
        self.verify(verifier, old, self.now, **self.expected(job))

        self.keys("remove", "k1")
        # A verifier's cached key keeps accepting until it refreshes, which is why rotation waits
        # for the last token to expire before removing a key.
        self.verify(verifier, old, self.now, **self.expected(job))
        with self.issuer.online():
            verifier.refresh()
        self.rejected("unknown key", verifier, old, self.now, **self.expected(job))
        fresh = self.issuer.verifier()
        self.discover(fresh)
        self.rejected("unknown key", fresh, old, self.now, **self.expected(job))
        self.verify(fresh, new, self.now, **self.expected(job))
        # A key ID that was never published is unknown even after a refresh.
        header = json.loads(_b64decode(new.split(".")[0]))
        unknown = _b64encode(json.dumps({**header, "kid": "k9"}).encode())
        fetched = fresh.fetches
        self.rejected("unknown key", fresh, unknown + new[new.index("."):], self.now, **self.expected(job))
        self.assertEqual(fresh.fetches, fetched + 1)

    def test_revocation_stops_new_tokens_but_not_issued_ones(self):
        self.environment()
        self.dispatch_run()
        claimed, scope, job, bearer = self.claim()
        self.launch(claimed, scope)
        verifier = self.issuer.verifier()
        self.discover(verifier)
        issued = self.mint(bearer)

        self.assertGreater(grants.revoke_job_grants(job, reason="operator_revoked"), 0)
        grant = ActionGrant.objects.get(job=job, kind="oidc")
        job.refresh_from_db()
        # The job is still running and has allowance left; only the revocation refuses it.
        self.assertEqual(job.status, "running")
        self.assertLess(grant.request_count, grants.OIDC_TOKENS_PER_GRANT)
        refused = self.ask(bearer)
        self.assertEqual(refused.status_code, 401, refused.content)
        grant.refresh_from_db()
        self.assertEqual(grant.request_count, 1)

        # The verifier can still accept the issued token until its expiry.
        exp = self.now + MAX_LIFETIME
        self.verify(verifier, issued, exp - 1, **self.expected(job))
        self.rejected("expired", verifier, issued, exp, **self.expected(job))

    def test_cancel_from_repository_api(self):
        self.environment()
        attempt = self.dispatch_run()
        claimed, scope, job, bearer = self.claim()
        self.launch(claimed, scope)
        verifier = self.issuer.verifier()
        self.discover(verifier)
        token = self.mint(bearer)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.member.post(
                f"{self.actions_url}/runs/{attempt.run_id}/cancel",
                json.dumps({"request_id": key()}),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(self.ask(bearer).status_code, 401)
        self.assertEqual(ActionGrant.objects.get(job=job, kind="oidc").request_count, 1)
        self.verify(verifier, token, self.now + MAX_LIFETIME - 1, **self.expected(job))
        self.rejected("expired", verifier, token, self.now + MAX_LIFETIME, **self.expected(job))

    def test_rerun_keeps_run_and_issues_a_different_job_identity(self):
        self.environment()
        attempt = self.dispatch_run()
        verifier = self.issuer.verifier()
        self.discover(verifier)
        jobs = {}
        for _ in range(2):
            claimed, scope, job, bearer = self.claim()
            jobs[job.matrix_key] = (job, self.mint(bearer))
            with self.captureOnCommitCallbacks(execute=True):
                self.drive(self.token, claimed, scope)
            self.assertEqual(self.ask(bearer).status_code, 401)
        self.assertEqual(self.rerun(attempt, client=self.member).status_code, 200)
        _, _, new, bearer = self.claim()
        old, token = jobs[new.matrix_key]
        first = self.verify(verifier, token, self.now, **self.expected(old))
        second = self.verify(verifier, self.mint(bearer), self.now, **self.expected(new))
        self.assertEqual(first["run_id"], second["run_id"])
        self.assertEqual((first["run_attempt"], second["run_attempt"]), ("1", "2"))
        self.assertNotEqual(first["job_id"], second["job_id"])
        with self.assertRaises(Rejected):
            self.verify(verifier, token, self.now, **self.expected(new))


class ReusableCallerTests(VerifierCase):
    def test_a_called_job_is_pinned_by_caller_and_called_workflow(self):
        self.commit = self.commit_files(
            {WORKFLOW_PATH: CALLER, ".github/workflows/reusable.yml": CALLED}, "call a reusable workflow"
        )
        policy = self.approve(WORKFLOW_PATH, self.commit, version=self.policy["version"])
        attempt = self.dispatch_run(policy)
        _c, _s, job, bearer = self.claim()
        self.assertEqual(job, ActionJob.objects.get(attempt=attempt, job_id="call/inner"))
        verifier = self.issuer.verifier()
        self.discover(verifier)
        token = self.mint(bearer)
        expected = self.expected(
            job, sub=f"repo:{self.slug}:ref:", called=".github/workflows/reusable.yml"
        )
        claims = self.verify(verifier, token, self.now, **expected)
        self.assertEqual((claims["job"], claims["job_id"]), ("call/inner", str(job.pk)))
        for name, value in (
            ("workflow_ref", f"{self.slug}/.github/workflows/reusable.yml@"),
            ("job_workflow_ref", f"{self.slug}/{WORKFLOW_PATH}@"),
            ("job", "inner"),
        ):
            with self.subTest(claim=name):
                self.rejected(name, verifier, token, self.now, **{**expected, name: value})
