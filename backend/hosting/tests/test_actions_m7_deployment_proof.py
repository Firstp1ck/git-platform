"""M7f3: deployment proofs signed by the platform for destinations that opt in."""

import hashlib
import hmac
import json
import logging
import os
import tempfile
import time
from datetime import timedelta
from functools import cache
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from hosting import destinations, receiver
from hosting.actions import deployment_proof, deployment_requests, keyfile, oidc
from hosting.models import ActionDeploymentAttempt, ActionDeploymentRequest

from . import test_delivery as delivery_tests
from .test_actions_m7_deployment_reconciliation import ABSENT, LOST
from .test_actions_m7_deployment_requests import ACCEPTED, ReceiverCase
from .test_actions_m7_oidc import _b64decode, verify

ORIGIN = "https://git.example"
ISSUER = ORIGIN + "/_actions/deployments"
AUDIENCE = "https://builds.example.org/deployments"


@cache
def pem(index):
    """Disposable test keys, generated once per process."""
    return oidc.new_key_pem()


def header(token):
    return json.loads(_b64decode(token.split(".")[0]))


class ProofCase(ReceiverCase):
    def setUp(self):
        super().setUp()
        self.keys_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.deployment_keys = self.keys_dir / "deployment-keys.json"
        self.oidc_keys = self.keys_dir / "oidc-keys.json"
        keyfile.write(self.deployment_keys, "d1", {"d1": pem(0)})
        keyfile.write(self.oidc_keys, "o1", {"o1": pem(1)})
        self.enterContext(
            override_settings(
                ACTIONS_DEPLOYMENT_KEYS=str(self.deployment_keys), ACTIONS_OIDC_KEYS=str(self.oidc_keys)
            )
        )
        self.proved = dict(self.target, deployment_proof=True)
        self.configure(self.proved, self.audit)

    def deliver(self, *replies, origin=ORIGIN, **options):
        """`send` with the installation's HTTPS origin set only for the operator command."""
        with override_settings(HTTPS_ORIGIN=origin):
            return self.send(*replies, **options)

    def keys_command(self, *args):
        out = StringIO()
        call_command("actions_deployment_keys", *args, stdout=out)
        return json.loads(out.getvalue())

    def jwks(self):
        return self.keys_command("jwks")

    def capture(self, status=202):
        """A receiver.send stand-in that records each outgoing request."""
        seen = []

        def answer(target, outgoing):
            seen.append(outgoing)
            return status

        return seen, answer

    def unsent(self, row, state="pending", attempts=0):
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count, row.attempts.count()), (state, attempts, attempts))

    def withheld(self, row, message, **changes):
        """The command fails with `message`, sends nothing and spends no attempt."""
        with self.assertRaises(CommandError) as raised:
            send, _ = self.deliver(lambda *a: self.fail("sent without a proof"), **changes)
        self.assertIn(message, str(raised.exception))
        self.assertIn("without spending an attempt", str(raised.exception))
        for private in (str(self.keys_dir), str(settings.DATA), "PRIVATE KEY"):
            self.assertNotIn(private, str(raised.exception))
        self.unsent(row)


class ConfigurationTests(ProofCase):
    def test_an_omitted_setting_keeps_the_revision_and_only_true_opts_in(self):
        row = dict(self.target)
        encoded = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
        legacy = hmac.new(settings.SECRET_KEY.encode(), b"gp-destination-v1." + encoded, "sha256").hexdigest()
        self.assertEqual(destinations.parse(row).revision, legacy)
        self.assertFalse(destinations.parse(row).deployment_proof)
        off = destinations.parse(dict(row, deployment_proof=False))
        on = destinations.parse(dict(row, deployment_proof=True))
        self.assertEqual((off.deployment_proof, on.deployment_proof), (False, True))
        self.assertEqual(len({legacy, off.revision, on.revision}), 3)
        self.assertEqual(on.url, AUDIENCE)
        for value in ("true", 1, None, [True]):
            with self.assertRaises(ValueError):
                destinations.parse(dict(row, deployment_proof=value))
        self.configure(dict(self.target, deployment_proof="yes"))
        self.assertEqual(destinations.configuration()[0], "invalid")

    def test_a_legacy_destination_never_loads_keys_or_sends_a_proof(self):
        self.configure(self.target, self.audit)
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        seen, answer = self.capture()
        with (
            override_settings(ACTIONS_DEPLOYMENT_KEYS=""),
            patch.object(deployment_proof, "load_keys", side_effect=AssertionError("keys loaded")),
        ):
            self.deliver(answer, origin=None)
        self.assertEqual([outgoing.proof for outgoing in seen], [None])
        message = receiver.request(destinations.configuration()[1]["builds"], seen[0]).decode()
        self.assertNotIn(receiver.PROOF_HEADER, message)
        row.refresh_from_db()
        self.assertEqual(row.state, "accepted")

    def test_changing_the_setting_stops_a_request_pinned_to_the_old_revision(self):
        self.configure(self.target, self.audit)
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        self.configure(self.proved, self.audit)
        send, _ = self.deliver()
        send.assert_not_called()
        row.refresh_from_db()
        self.assertEqual((row.state, row.reason, row.attempt_count), ("stopped", "receiver_changed", 0))


class SignedRequestTests(ProofCase):
    disposable_receiver = delivery_tests.DeliveryTests.disposable_receiver

    def test_a_local_receiver_gets_one_proof_that_verifies_against_the_published_keys(self):
        self.post_environment(receiver="builds")
        deployment = self.deploy(artifact=True)
        row = self.request_of(deployment)
        pool, receive, client, names = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        future = pool.submit(receive, ACCEPTED)
        now = int(time.time())
        with override_settings(HTTPS_ORIGIN=ORIGIN), patch.object(receiver.time, "time", return_value=now):
            output = self.operate("deliver_deployments")
        self.assertIn("sent: 1", output)
        start, headers, body = future.result(timeout=4)
        self.assertEqual((start, names, body), ("POST /deployments HTTP/1.1", ["builds.example.org"], row.body.encode()))
        signed = f"{now}.{row.deployment_id}.".encode() + body
        signature = hmac.new(bytes.fromhex(self.target["key"]), signed, "sha256").hexdigest()
        self.assertTrue(hmac.compare_digest(headers["X-GP-Signature"], "sha256=" + signature))

        token = headers[receiver.PROOF_HEADER]
        self.assertEqual(header(token), {"alg": "RS256", "kid": "d1", "typ": "gp-deployment+jwt"})
        claims = verify(token, self.jwks())
        job = deployment.job
        expected = {
            "iss": ISSUER,
            "aud": AUDIENCE,
            "repository_id": self.repo_row.pk,
            "run_id": job.attempt.run_id,
            "attempt": job.attempt.attempt_number,
            "job_id": job.pk,
            "deployment_id": deployment.pk,
            "job": "deploy",
            "workflow": job.attempt.run.path,
            "job_workflow": job.attempt.run.path,
            "commit": deployment.sha,
            "environment": "production",
            "method": "POST",
            "path": "/deployments",
            "body_sha256": hashlib.sha256(body).hexdigest(),
        }
        self.assertEqual({k: claims[k] for k in expected}, expected)
        self.assertEqual(set(claims), set(expected) | {"iat", "nbf", "exp", "jti"})
        for name in ("repository_id", "run_id", "attempt", "job_id", "deployment_id", "iat", "nbf", "exp"):
            self.assertIs(type(claims[name]), int, name)
        self.assertEqual((claims["nbf"], claims["exp"]), (claims["iat"], claims["iat"] + 60))
        self.assertLessEqual(abs(claims["iat"] - now), 5)
        # The OIDC keys never verify a proof, and the stored body is unchanged.
        with override_settings(HTTPS_ORIGIN=ORIGIN):
            oidc_jwks = oidc.published_keys()
        with self.assertRaises(StopIteration):
            verify(token, oidc_jwks)
        self.assertEqual(json.loads(row.body)["deployment_id"], deployment.pk)
        self.assertNotIn("proof", row.body)

    def test_the_proof_is_one_header_and_never_a_header_injection(self):
        target = destinations.parse(self.proved)
        outgoing = deployment_requests.Outgoing('{"a":1}', 7, "aa.bb.cc")
        message = receiver.request(target, outgoing).decode()
        self.assertEqual(message.count(receiver.PROOF_HEADER + ":"), 1)
        self.assertIn("\r\nX-GP-Deployment-Proof: aa.bb.cc\r\n", message)
        for bad in ("aa.bb.cc\r\nX-Evil: 1", "aa.bb", "aa.b b.cc", ""):
            with self.assertRaises(ValueError):
                receiver.request(target, deployment_requests.Outgoing("{}", 7, bad))
        query = receiver.query_request(target, 7).decode()
        self.assertNotIn(receiver.PROOF_HEADER, query)

    def test_a_job_token_is_never_a_proof(self):
        self.post_environment(receiver="builds")
        self.deploy()
        seen, answer = self.capture()
        self.deliver(answer)
        token = seen[0].proof
        with override_settings(HTTPS_ORIGIN=ORIGIN):
            job_token = oidc.sign(oidc.load_keys(), {"iss": ORIGIN + "/_actions/oidc", "aud": AUDIENCE})
        self.assertEqual(header(job_token)["typ"], "JWT")
        with self.assertRaises(StopIteration):
            verify(job_token, self.jwks())
        self.assertEqual(header(token)["typ"], deployment_proof.TYPE)


class FreshnessTests(ProofCase):
    def test_a_delayed_send_and_a_resend_after_a_404_get_fresh_proofs(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        later = timezone.now() + timedelta(hours=2)
        seen, _ = self.capture()

        def lost(target, outgoing):
            seen.append(outgoing)
            raise LOST

        with patch.object(timezone, "now", return_value=later):
            self.deliver(lost)
        self.unsent(row, "unresolved", 1)
        first = verify(seen[0].proof, self.jwks())
        self.assertEqual(first["iat"], int(later.timestamp()))

        # Long after the first proof expired, the ledger confirms absence and the resend is fresh.
        retry = later + timedelta(minutes=30)
        with patch.object(timezone, "now", return_value=retry):
            self.deliver(lambda target, outgoing: seen.append(outgoing) or 202, query=[ABSENT])
        second = verify(seen[1].proof, self.jwks())
        self.assertGreater(first["exp"], first["iat"])
        self.assertLess(first["exp"], second["iat"])
        self.assertEqual(second["iat"], int(retry.timestamp()))
        self.assertNotEqual(first["jti"], second["jti"])
        self.assertNotEqual(seen[0].proof, seen[1].proof)
        self.assertEqual((seen[0].body, seen[0].delivery), (seen[1].body, seen[1].delivery))
        self.assertEqual(first["body_sha256"], second["body_sha256"])
        self.assertEqual(self.queried.call_count, 1)
        self.assertEqual(self.queried.call_args.args[1], row.deployment_id)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count), ("accepted", 2))

    def test_an_ambiguous_ledger_answer_neither_resends_nor_signs(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        self.deliver(LOST)
        with patch.object(deployment_proof, "load_keys", side_effect=AssertionError("signed")):
            send, _ = self.deliver(query=[(503, None)])
        send.assert_not_called()
        self.unsent(row, "unresolved", 1)

    def test_a_withheld_resend_keeps_the_hold_and_asks_again(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy())
        self.deliver(LOST)
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=""), self.assertRaises(CommandError):
            self.deliver(lambda *a: self.fail("sent"), query=[ABSENT])
        self.unsent(row, "unresolved", 1)
        seen, answer = self.capture()
        self.deliver(answer, query=[ABSENT])
        self.assertEqual(len(seen), 1)
        row.refresh_from_db()
        self.assertEqual((row.state, row.attempt_count), ("accepted", 2))


class RefusalTests(ProofCase):
    def setUp(self):
        super().setUp()
        self.post_environment(receiver="builds")
        self.row = self.request_of(self.deploy())

    def test_missing_keys_or_origin_withhold_the_send_without_spending_an_attempt(self):
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=""):
            self.withheld(self.row, "GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS")
        self.withheld(self.row, "GIT_PLATFORM_HTTPS_ORIGIN", origin=None)
        self.deployment_keys.unlink()
        self.withheld(self.row, "cannot be opened")
        keyfile.write(self.deployment_keys, "d1", {"d1": pem(0)})
        os.chmod(self.deployment_keys, 0o640)
        self.withheld(self.row, "without group or other permissions")
        os.chmod(self.deployment_keys, 0o600)
        seen, answer = self.capture()
        self.deliver(answer)
        self.assertEqual(len(seen), 1)

    def test_shared_or_duplicated_key_material_is_refused(self):
        keyfile.write(self.deployment_keys, "renamed", {"renamed": pem(1)})
        self.withheld(self.row, "shares a key with the OIDC key file")
        keyfile.write(self.deployment_keys, "d1", {"d1": pem(0), "copy": pem(0)})
        self.withheld(self.row, "same key under two key IDs")
        keyfile.write(self.deployment_keys, "d1", {"d1": pem(0)})
        os.chmod(self.oidc_keys, 0o644)
        self.withheld(self.row, "cannot be confirmed separate")
        with self.assertRaisesMessage(CommandError, "cannot be confirmed separate"):
            self.keys_command("jwks")
        with override_settings(ACTIONS_OIDC_KEYS=""):
            seen, answer = self.capture()
            self.deliver(answer)
        self.assertEqual(len(seen), 1)

    def test_a_signing_failure_spends_nothing_and_names_no_detail(self):
        with patch.object(oidc, "sign", side_effect=RuntimeError("secret detail")):
            self.withheld(self.row, "could not be signed")
        try:
            with patch.object(oidc, "sign", side_effect=RuntimeError("secret detail")):
                self.deliver()
        except CommandError as error:
            self.assertNotIn("secret detail", str(error))

    def test_fresh_checks_still_stop_a_request_before_any_key_is_read(self):
        self.revoke_authority()
        with patch.object(deployment_proof, "load_keys", side_effect=AssertionError("keys loaded")):
            send, _ = self.deliver()
        send.assert_not_called()
        self.row.refresh_from_db()
        self.assertEqual((self.row.state, self.row.reason, self.row.attempt_count), ("stopped", "authority_revoked", 0))

    def revoke_authority(self):
        User.objects.filter(username="lab").update(is_active=False)

    def test_the_batch_deadline_is_checked_before_signing(self):
        with patch.object(deployment_proof, "load_keys", side_effect=AssertionError("keys loaded")):
            self.assertIsNone(deployment_requests.admit(self.repo_row.pk, (), time.monotonic()))
        self.unsent(self.row)

    def test_signing_must_leave_time_for_the_post_and_commit(self):
        elapsed = 0
        sign = oidc.sign

        def slow_sign(*args, **kwargs):
            nonlocal elapsed
            elapsed = 55
            return sign(*args, **kwargs)

        clock = SimpleNamespace(monotonic=lambda: elapsed)
        with patch.object(deployment_requests, "time", clock), patch.object(oidc, "sign", side_effect=slow_sign):
            send, _ = self.deliver(202)
        self.assertEqual(elapsed, 55)
        send.assert_not_called()
        self.unsent(self.row)
        self.deliver(202)
        self.unsent(self.row, "accepted", 1)

    def test_proof_lifetime_starts_after_loading_the_keys(self):
        now = timezone.now()
        ready = now + timedelta(seconds=8)
        load = deployment_proof.load_keys

        def slow_load():
            keys = load()
            clock.return_value = ready
            return keys

        seen, answer = self.capture()
        with patch.object(timezone, "now", return_value=now) as clock:
            with patch.object(deployment_proof, "load_keys", side_effect=slow_load):
                self.deliver(answer)
        claims = verify(seen[0].proof, self.jwks())
        self.assertEqual(claims["iat"], int(ready.timestamp()))
        self.assertEqual(claims["exp"], int(ready.timestamp()) + 60)
        self.assertEqual(self.row.attempts.get().started_at, ready)

    def test_an_opted_in_destination_never_gets_an_unsigned_post(self):
        target = destinations.configuration()[1]["builds"]
        with patch.object(receiver, "send") as send, self.assertRaises(RuntimeError):
            deployment_requests.transmit(target, self.row)
        legacy = destinations.parse(self.target)
        with patch.object(receiver, "send") as send2, self.assertRaises(RuntimeError):
            deployment_requests.transmit(legacy, self.row, deployment_proof.Proof("aa.bb.cc"))
        send.assert_not_called()
        send2.assert_not_called()

    def test_only_a_succeeded_job_is_signed(self):
        row = SimpleNamespace(deployment=SimpleNamespace(job=SimpleNamespace(status="failed")))
        with patch.object(deployment_proof, "load_keys", side_effect=AssertionError("keys loaded")):
            with self.assertRaisesMessage(deployment_proof.Unavailable, "succeeded"):
                deployment_proof.prepare(row, None)


class PrivacyTests(ProofCase):
    def test_the_proof_is_never_stored_logged_or_shown(self):
        self.post_environment(receiver="builds")
        row = self.request_of(self.deploy(artifact=True))
        seen, _ = self.capture()

        def lost(target, outgoing):
            seen.append(outgoing)
            raise LOST

        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("hosting").debug("marker")
            _, output = self.deliver(lost)
        token = seen[0].proof
        jti = verify(token, self.jwks())["jti"]
        signature = token.rsplit(".", 1)[1]
        self.assertNotIn(token, repr(seen[0]))
        proof = deployment_proof.Proof(token)
        self.assertNotIn(token, repr(proof) + str(proof))
        texts = [output, "\n".join(logs.output)]
        texts.append(json.dumps(self.member.get(f"{self.actions_url}/deployments/{row.deployment_id}").json()))
        with connection.cursor() as cursor:
            for table in connection.introspection.table_names(cursor):
                cursor.execute(f'SELECT * FROM "{table}"')
                texts.append(repr(cursor.fetchall()))
        for text in texts:
            for secret in (signature, jti):
                self.assertNotIn(secret, text)
        self.assertTrue(ActionDeploymentAttempt.objects.filter(request=row).exists())
        self.assertEqual(ActionDeploymentRequest.objects.get(pk=row.pk).body, row.body)


class KeyCommandTests(ProofCase):
    def test_neither_command_can_rewrite_a_shared_key_file(self):
        keyfile.write(self.oidc_keys, "o1", {"o1": pem(1), "o2": pem(0)})
        alias = self.keys_dir / "alias"
        alias.hardlink_to(self.oidc_keys)
        before = self.oidc_keys.read_bytes()
        for path in (self.oidc_keys, alias):
            with override_settings(ACTIONS_DEPLOYMENT_KEYS=str(path)):
                for command in ("actions_deployment_keys", "actions_oidc"):
                    for action in ("activate", "remove"):
                        with self.assertRaisesMessage(CommandError, "separate files"):
                            call_command(command, action, "o2", stdout=StringIO())
                        self.assertTrue(path.read_bytes() == self.oidc_keys.read_bytes() == before)

    def test_neither_command_can_create_a_shared_key_file_through_a_directory_alias(self):
        alias = self.keys_dir / "alias"
        alias.symlink_to(self.keys_dir, target_is_directory=True)
        path = self.keys_dir / "initial"
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=str(alias / "initial"), ACTIONS_OIDC_KEYS=str(path)):
            for command in ("actions_deployment_keys", "actions_oidc"):
                with self.assertRaisesMessage(CommandError, "separate files"):
                    call_command(command, "add", "first", stdout=StringIO())
                self.assertFalse(path.exists())

    def test_rotation_publishes_activates_and_retires_without_editing_the_destination(self):
        self.assertEqual([k["kid"] for k in self.jwks()["keys"]], ["d1"])
        for jwk in self.jwks()["keys"]:
            self.assertEqual(set(jwk), {"kty", "kid", "use", "alg", "n", "e"})
        self.assertEqual(self.keys_command("add", "d2"), {"added": "d2", "active": "d1"})
        self.assertEqual([k["kid"] for k in self.jwks()["keys"]], ["d1", "d2"])
        status = self.keys_command("status")
        self.assertEqual((status["active"], [k["kid"] for k in status["keys"]]), ("d1", ["d1", "d2"]))
        self.assertNotIn("PRIVATE", json.dumps(status) + json.dumps(self.jwks()))

        self.post_environment(receiver="builds")
        revision = self.env().receiver_revision
        self.deploy()
        seen, answer = self.capture()
        self.deliver(answer)
        self.assertEqual(header(seen[-1].proof)["kid"], "d1")
        published = self.jwks()

        self.keys_command("activate", "d2")
        self.deploy()
        self.deliver(answer)
        self.assertEqual(header(seen[-1].proof)["kid"], "d2")
        verify(seen[-1].proof, published)
        self.keys_command("remove", "d1")
        self.assertEqual([k["kid"] for k in self.jwks()["keys"]], ["d2"])
        with self.assertRaises(StopIteration):
            verify(seen[0].proof, self.jwks())
        self.assertEqual(self.env().receiver_revision, revision)
        self.assertEqual(
            list(ActionDeploymentRequest.objects.order_by("pk").values_list("state", flat=True)),
            ["accepted", "accepted"],
        )

    def test_a_key_shared_with_the_oidc_file_can_still_be_removed(self):
        keyfile.write(self.deployment_keys, "d1", {"d1": pem(0), "shared": pem(1)})
        with self.assertRaisesMessage(CommandError, "shares a key"):
            self.keys_command("status")
        self.assertEqual(self.keys_command("remove", "shared"), {"remove": "shared", "active": "d1"})
        self.assertEqual([k["kid"] for k in self.keys_command("status")["keys"]], ["d1"])

    def test_the_command_needs_its_own_file(self):
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=""):
            with self.assertRaisesMessage(CommandError, "GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS"):
                self.keys_command("add", "d9")
            with self.assertRaisesMessage(CommandError, "GIT_PLATFORM_ACTIONS_DEPLOYMENT_KEYS"):
                self.keys_command("jwks")
        inside = Path(settings.DATA) / "keys.json"
        with override_settings(ACTIONS_DEPLOYMENT_KEYS=str(inside)):
            with self.assertRaisesMessage(CommandError, "outside the data directory"):
                self.keys_command("add", "d9")
