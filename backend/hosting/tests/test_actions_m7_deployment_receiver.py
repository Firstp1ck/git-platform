"""A disposable receiver verifies deployment proofs with operator-provisioned public keys."""

import base64
import hashlib
import hmac
import io
import json
from datetime import timedelta
from unittest.mock import patch

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from hosting import receiver
from hosting.models import ActionDeployment

from . import test_delivery
from .test_actions_m7_deployment_reconciliation import reply
from .test_actions_m7_deployment_requests import ReceiverCase
from .test_actions_m7_environments import WORKFLOW, WORKFLOW_PATH
from .test_actions_m7_oidc_tokens import ORIGIN, TokenHelpers

AUDIENCE = "https://builds.example.org/deployments"
PROOF = "X-GP-Deployment-Proof"


def decode(value):
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode() != value:
        raise ValueError("noncanonical base64url")
    return raw


def unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON member")
    return fields


class Ledger:
    """One receiver, with an independent policy for the expected deployment and artifact."""

    def __init__(self, key, expected):
        self.key = key
        self.expected = expected
        self.entries = {}
        self.effects = 0

    def install(self, jwks):
        keys = {}
        for key in jwks["keys"]:
            if (key["kty"], key["alg"], key["use"]) != ("RSA", "RS256", "sig"):
                raise ValueError("unexpected signing key")
            numbers = rsa.RSAPublicNumbers(
                int.from_bytes(decode(key["e"]), "big"), int.from_bytes(decode(key["n"]), "big")
            )
            keys[key["kid"]] = numbers.public_key()
        self.keys = keys

    def authenticate(self, headers, body, now):
        timestamp = int(headers["X-GP-Time"])
        delivery = headers["X-GP-Delivery"]
        signed = f"{timestamp}.{delivery}.".encode() + body
        mac = hmac.new(self.key, signed, "sha256").hexdigest()
        if abs(now - timestamp) > 300 or not hmac.compare_digest(
            headers["X-GP-Signature"], "sha256=" + mac
        ):
            raise ValueError("transport")
        if (
            delivery != str(self.expected["deployment_id"])
            or headers["Host"] != "builds.example.org"
        ):
            raise ValueError("destination or delivery")

    def verify(self, start, headers, body, now):
        self.authenticate(headers, body, now)
        if start != "POST /deployments HTTP/1.1" or PROOF not in headers:
            raise ValueError("expected proof on deployment POST")
        head, payload, signature = headers[PROOF].split(".")
        header = json.loads(decode(head), object_pairs_hook=unique)
        if not isinstance(header, dict) or set(header) != {"typ", "alg", "kid"}:
            raise ValueError("header")
        if header["typ"] != "gp-deployment+jwt" or header["alg"] != "RS256":
            raise ValueError("token type")
        key = self.keys.get(header["kid"])
        if key is None:
            raise ValueError("untrusted key")
        key.verify(
            decode(signature), f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        claims = json.loads(decode(payload), object_pairs_hook=unique)
        if any(type(claims[k]) is not int for k in ("iat", "nbf", "exp")) or not (
            claims["iat"] == claims["nbf"] <= now < claims["exp"] == claims["iat"] + 60
        ):
            raise ValueError("time")
        if not isinstance(claims["jti"], str) or not claims["jti"]:
            raise ValueError("missing proof ID")
        for name, value in self.expected.items():
            if type(claims.get(name)) is not type(value) or claims[name] != value:
                raise ValueError(name)
        if claims["body_sha256"] != hashlib.sha256(body).hexdigest():
            raise ValueError("request digest")
        document = json.loads(body, object_pairs_hook=unique)
        for name in ("deployment_id", "run_id", "attempt", "job", "commit", "environment"):
            if document[name] != claims[name]:
                raise ValueError("job binding")
        if document["repository"]["id"] != claims["repository_id"]:
            raise ValueError("repository binding")
        return claims

    def accept(self, claims):
        identity = claims["iss"], claims["deployment_id"]
        if identity in self.entries:
            if self.entries[identity] != claims["body_sha256"]:
                raise ValueError("changed deployment")
            return
        self.entries[identity] = claims["body_sha256"]
        self.effects += 1

    def query(self, start, headers, body, now):
        self.authenticate(headers, body, now)
        delivery = self.expected["deployment_id"]
        if start != f"GET /deployments/{delivery} HTTP/1.1" or body or PROOF in headers:
            raise ValueError("expected a ledger read")
        if (self.expected["iss"], delivery) not in self.entries:
            return reply(404)
        result = b'{"state":"accepted"}'
        return reply(200, result, Content_Length=len(result))


def manage(*args):
    output = io.StringIO()
    call_command("actions_deployment_keys", *args, stdout=output)
    return json.loads(output.getvalue())


class ReceiverProofTests(TokenHelpers, ReceiverCase):
    disposable_receiver = test_delivery.DeliveryTests.disposable_receiver
    workflow = WORKFLOW.replace(
        "    environment: production\n",
        "    environment: production\n    permissions:\n      id-token: write\n      contents: read\n",
    )

    def setUp(self):
        super().setUp()
        self.enterContext(
            override_settings(
                ACTIONS_DEPLOYMENT_KEYS=str(self.config.parent / "keys.json"),
                ACTIONS_OIDC_AUDIENCES=frozenset({AUDIENCE}),
            )
        )
        self.configure(dict(self.target, deployment_proof=True))
        self.environment(receiver="builds", reviewers="lab")
        attempt = self.start()
        self.assertEqual(self.decide(attempt, self.owner).status_code, 200)
        job = self.claim()
        issued = self.request_token(job.oidc_token, AUDIENCE)
        self.assertEqual(issued.status_code, 200)
        self.job_token = issued.json()["value"]
        self.identity = self.claims(issued)
        self.assertEqual(self.identity["job_id"], str(job.job.pk))
        self.assertEqual(self.identity["aud"], AUDIENCE)
        self.upload(job, "dist")
        self.finish(job)
        self.assertEqual(self.request_token(job.oidc_token, AUDIENCE).status_code, 401)
        self.run_job("after")
        self.job_row = self.job(attempt)
        deployment = ActionDeployment.objects.get(job=self.job_row)
        self.row = self.request_of(deployment)
        self.ledger = Ledger(
            bytes.fromhex(self.target["key"]),
            dict(
                iss=ORIGIN + "/_actions/deployments",
                aud=AUDIENCE,
                repository_id=self.repo_row.pk,
                workflow=WORKFLOW_PATH,
                job_workflow=WORKFLOW_PATH,
                commit=self.commit,
                environment="production",
                job="deploy",
                job_id=self.job_row.pk,
                run_id=attempt.run_id,
                attempt=1,
                deployment_id=deployment.pk,
                method="POST",
                path="/deployments",
            ),
        )
        self.enterContext(override_settings(HTTPS_ORIGIN=ORIGIN))
        # The two trust stores deliberately use the same key ID for different keys.
        manage("add", "k1")
        self.ledger.install(manage("jwks"))
        self.pool, self.receive, client, self.names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))

    def deliver(self, when, *handlers):
        now = int(when.timestamp())
        with patch.object(timezone, "now", return_value=when), patch("time.time", return_value=now):
            futures = [self.pool.submit(self.receive, handler) for handler in handlers]
            self.operate("deliver_deployments")
            messages = [future.result(timeout=5) for future in futures]
        self.row.refresh_from_db()
        return messages

    def test_delayed_delivery_and_recovery_with_key_rotation(self):
        grants = self.job_row.grants
        before = list(grants.order_by("pk").values_list("pk", "expires_at", "revoked_at"))
        self.assertTrue(before)
        when = timezone.now() + timedelta(hours=3)
        self.assertTrue(all(expiry < when and revoked for _, expiry, revoked in before))
        self.assertLess(self.identity["exp"], int(when.timestamp()))
        proofs = []

        def lose_reply(start, headers, body):
            claims = self.ledger.verify(start, headers, body, now)
            proofs.append(claims)
            if len(proofs) == 2:
                self.ledger.accept(claims)
            # The first connection drops before the effect, the second immediately after it.
            return None

        def query(start, headers, body):
            return self.ledger.query(start, headers, body, now)

        now = int(when.timestamp())
        (original,) = self.deliver(when, lose_reply)
        self.assertEqual((self.row.state, self.ledger.effects), ("unresolved", 0))
        self.assertEqual(original[2], self.row.body.encode())
        self.assertEqual(json.loads(original[2])["artifacts"][0]["name"], "dist")
        self.assertEqual(proofs[0]["iat"], now)
        self.check_rejections(original, now)

        manage("add", "second")
        self.ledger.install(manage("jwks"))
        self.ledger.verify(*original, now + 59)
        manage("activate", "second")
        when += timedelta(hours=1)
        now = int(when.timestamp())
        _, retry = self.deliver(when, query, lose_reply)
        self.assertEqual((self.row.state, self.ledger.effects), ("unresolved", 1))
        self.assertEqual(original[2], retry[2])
        self.assertNotEqual(proofs[0]["jti"], proofs[1]["jti"])
        self.assertEqual(proofs[1]["iat"], now)
        self.ledger.accept(self.ledger.verify(*retry, now))
        with self.assertRaisesRegex(ValueError, "changed deployment"):
            self.ledger.accept(dict(proofs[1], body_sha256="0" * 64))

        manage("remove", "k1")
        self.ledger.install(manage("jwks"))
        self.ledger.verify(*retry, now)
        with self.assertRaisesRegex(ValueError, "untrusted key"):
            self.ledger.verify(*original, proofs[0]["iat"])
        when += timedelta(hours=1)
        now = int(when.timestamp())
        # The ledger must still settle a recorded effect during a signer outage.
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=""):
            self.deliver(when, query)
        self.assertEqual((self.row.state, self.row.attempt_count), ("accepted", 2))
        self.assertEqual(self.ledger.effects, 1)
        self.assertEqual(self.names, ["builds.example.org"] * 4)
        self.assertEqual(
            list(grants.order_by("pk").values_list("pk", "expires_at", "revoked_at")), before
        )

    def check_rejections(self, message, now):
        start, headers, body = message
        for name, value in tuple(self.ledger.expected.items()):
            if name == "deployment_id":
                continue
            other = value + 1 if type(value) is int else "other"
            with self.subTest(name=name), patch.dict(self.ledger.expected, {name: other}):
                with self.assertRaisesRegex(ValueError, name):
                    self.ledger.verify(*message, now)
        with self.assertRaisesRegex(ValueError, "expected proof"):
            self.ledger.verify(start, {k: v for k, v in headers.items() if k != PROOF}, body, now)
        with self.assertRaisesRegex(ValueError, "transport"):
            self.ledger.verify(start, {**headers, "X-GP-Signature": ""}, body, now)
        with self.assertRaisesRegex(ValueError, "token type"):
            self.ledger.verify(start, {**headers, PROOF: self.job_token}, body, now)
        with self.assertRaisesRegex(ValueError, "time"):
            self.ledger.verify(*message, now - 1)
        with self.assertRaisesRegex(ValueError, "time"):
            self.ledger.verify(*message, now + 60)
        token = headers[PROOF]
        head, payload, signature = token.split(".")
        with self.assertRaisesRegex(ValueError, "destination or delivery"):
            self.ledger.verify(start, {**headers, "Host": "other.example.org"}, body, now)
        with self.assertRaisesRegex(ValueError, "expected proof"):
            self.ledger.verify("POST /other HTTP/1.1", headers, body, now)
        signature = ("B" if signature[0] == "A" else "A") + signature[1:]
        with self.assertRaises(InvalidSignature):
            self.ledger.verify(
                start, {**headers, PROOF: f"{head}.{payload}.{signature}"}, body, now
            )
        changed = body + b" "
        mac = hmac.new(
            self.ledger.key, f"{now}.{self.row.deployment_id}.".encode() + changed, "sha256"
        )
        with self.assertRaisesRegex(ValueError, "request digest"):
            self.ledger.verify(
                start, {**headers, "X-GP-Signature": "sha256=" + mac.hexdigest()}, changed, now
            )
