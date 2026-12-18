import fcntl
import hmac
import io
import json
import os
import secrets
import socket
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

from django.core.management import CommandError, call_command
from django.utils import timezone

from hosting import delivery, receiver
from hosting.models import Audit, Delivery, DeliveryAttempt, Subscription

from .base import git
from .test_extensions import MANIFEST
from .test_integrations import EXAMPLES, IntegrationCase
from .test_reviews import key

CONNECT = socket.socket.connect


class DeliveryTests(IntegrationCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.object(
                socket.socket, "connect", side_effect=AssertionError("Unexpected network access")
            )
        )
        self.hook = self.subscribe()
        self.open_issue()
        self.url_one = self.deliveries + "/1"

    def run_worker(self, limit=10):
        return self.operate("deliver_events", limit=limit)

    def history(self):
        return self.owner.get(self.url_one).json()

    def disarm(self):
        output = io.StringIO()
        call_command("disarm_deliveries", stdout=output)
        return output.getvalue()

    def disposable_receiver(self):
        cert = self.root / "cert.pem"
        private = self.root / "test.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=builds.example.org",
                "-addext",
                "subjectAltName=DNS:builds.example.org",
                "-out",
                str(cert),
                "-keyout",
                str(private),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert, private)
        names = []
        server.set_servername_callback(lambda sock, name, context: names.append(name))
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client.load_verify_locations(cafile=str(cert))
        listener = self.enterContext(socket.socket())
        listener.settimeout(3)
        listener.bind(("127.0.0.1", 0))
        listener.listen()

        def connect(sock, address):
            self.assertEqual(address, ("1.1.1.1", 443))
            CONNECT(sock, listener.getsockname())

        self.enterContext(patch.object(socket.socket, "connect", connect))
        self.enterContext(
            patch.object(socket, "getaddrinfo", side_effect=AssertionError("Unexpected DNS"))
        )
        pool = self.enterContext(ThreadPoolExecutor(max_workers=1))

        def receive(reply, wait=None):
            raw, _ = listener.accept()
            raw.settimeout(3)
            with raw, server.wrap_socket(raw, server_side=True) as stream:
                wire = b""
                while b"\r\n\r\n" not in wire:
                    block = stream.recv(1024)
                    if not block or len(wire) > 4096:
                        raise AssertionError("Invalid request")
                    wire += block
                head, body = wire.split(b"\r\n\r\n", 1)
                start, *lines = head.decode().split("\r\n")
                fields = dict(line.split(": ", 1) for line in lines)
                if len({name.lower() for name in fields}) != len(lines):
                    raise AssertionError("Duplicate request header")
                while len(body) < int(fields["Content-Length"]):
                    block = stream.recv(1024)
                    if not block:
                        raise AssertionError("Incomplete request")
                    body += block
                if wait:
                    wait.wait(timeout=3)
                if callable(reply):
                    reply = reply(start, fields, body)
                if reply:
                    stream.sendall(reply)
                return start, fields, body

        return pool, receive, client, names

    def test_release_notifier_signed_retry_has_one_effect(self):
        self.write(f"{self.hooks}/{self.hook}/remove")
        self.configure(dict(self.target, manifest=MANIFEST))
        hook = self.subscribe("release.published")
        self.open_issue()
        git(self.bare, "tag", "-a", "v1", self.head, "-m", "release")
        fields = dict(
            tag="v1",
            title="Private title",
            notes="Private notes",
            visibility="private",
            request_id=key(),
            oid=git(self.bare, "rev-parse", "refs/tags/v1"),
        )
        for _ in range(2):
            release = self.write(self.url + "/releases", **fields)
        row = Delivery.objects.get(hook_id=hook)
        self.blocked("UPDATE hosting_delivery SET body='{}' WHERE id=%s", (row.pk,))
        expected = dict(
            delivery=str(row.delivery),
            event="release.published",
            oid=self.head,
            occurred_at=self.owner.get(f"{self.deliveries}/{row.pk}").json()["occurred_at"],
            repo_id=self.repo_row.pk,
            subject_id=release["id"],
        )
        pool, receive, client, _ = self.disposable_receiver()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        seen = set()
        notifications = []
        for attempt, reply in enumerate((None, b"HTTP/1.1 204 No Content\r\n\r\n")):
            if attempt:
                self.write(f"{self.deliveries}/{row.pk}/retry", attempt="1")
            future = pool.submit(receive, reply)
            now = int(time.time()) + attempt
            with patch.object(receiver.time, "time", return_value=now):
                self.run_worker()
            _, headers, body = future.result(timeout=4)
            self.assertEqual(headers["X-GP-Time"], str(now))
            identifier = headers["X-GP-Delivery"]
            self.assertEqual(identifier, str(row.delivery))
            signed = f"{now}.{identifier}.".encode() + body
            signature = hmac.new(bytes.fromhex(self.target["key"]), signed, "sha256").hexdigest()
            self.assertTrue(hmac.compare_digest(headers["X-GP-Signature"], "sha256=" + signature))
            self.assertEqual(body, row.body.encode())
            self.assertEqual(json.loads(body), expected)
            if identifier not in seen:
                seen.add(identifier)
                notifications.append(json.loads(body))
        self.assertEqual(notifications, [expected])
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempt_count), ("delivered", 2))

    def test_tls_post_signature_redirect_and_lost_response(self):
        vector = EXAMPLES["signature"]
        headers = vector["headers"]
        self.assertEqual(
            receiver.signed_headers(
                bytes(range(32)),
                headers["X-GP-Delivery"],
                vector["body"].encode(),
                int(headers["X-GP-Time"]),
            ),
            headers,
        )
        pool, receive, client, names = self.disposable_receiver()
        self.decision(self.declare())
        self.assertEqual(Delivery.objects.count(), 1)
        untrusted = pool.submit(receive, None)
        self.run_worker()
        with self.assertRaises(ssl.SSLError):
            untrusted.result(timeout=4)
        self.assertEqual(self.history()["last"]["outcome"], "transport")
        first = Delivery.objects.get()
        self.enterContext(patch.object(receiver, "trust", return_value=client))
        for number, reply, expected in (
            (1, None, "transport"),
            (
                2,
                b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 307 Moved\r\nLocation: https://other.invalid\r\n\r\nprivate",
                "rejected",
            ),
        ):
            self.write(self.url_one + "/retry", attempt=str(number))
            future = pool.submit(receive, reply)
            timestamp = int(time.time()) + number
            with patch.object(receiver.time, "time", return_value=timestamp):
                self.run_worker()
            start, fields, body = future.result(timeout=4)
            self.assertEqual(start, "POST /events HTTP/1.1")
            self.assertEqual(fields["Host"], self.target["host"])
            self.assertEqual(fields["Content-Type"], "application/json")
            self.assertEqual(
                set(fields), {"Host", "Content-Length", "Content-Type", "Connection", *headers}
            )
            self.assertEqual(fields["X-GP-Time"], str(timestamp))
            self.assertEqual(fields["X-GP-Delivery"], str(first.delivery))
            signed = f"{timestamp}.{first.delivery}.".encode() + body
            self.assertEqual(
                fields["X-GP-Signature"],
                "sha256="
                + hmac.new(bytes.fromhex(self.target["key"]), signed, "sha256").hexdigest(),
            )
            self.assertEqual(body, first.body.encode())
            self.assertEqual(
                json.loads(body),
                dict(
                    json.loads(vector["body"]),
                    delivery=str(first.delivery),
                    occurred_at=self.history()["occurred_at"],
                    subject_id=1,
                    repo_id=self.repo_row.pk,
                ),
            )
            self.assertEqual(self.history()["last"]["outcome"], expected)
        self.assertEqual(self.history()["status"], "failed")
        self.assertNotIn("private", json.dumps(self.history()))
        self.open_issue()
        future = pool.submit(receive, b"HTTP/1.1 204 No Content\r\n\r\n")
        self.run_worker()
        future.result(timeout=4)
        self.assertEqual(Delivery.objects.last().status, "delivered")
        self.open_issue()
        release = Event()
        future = pool.submit(receive, None, release)
        try:
            with patch.object(receiver, "ATTEMPT_SECONDS", 0.5):
                self.run_worker()
        finally:
            release.set()
        future.result(timeout=4)
        self.assertEqual(DeliveryAttempt.objects.last().outcome, "timeout")
        self.assertEqual(names, [self.target["host"]] * 5)
        self.configure(dict(self.target, host="mismatch.invalid"))
        self.write(f"{self.hooks}/{self.hook}/remove")
        self.subscribe()
        self.open_issue()
        future = pool.submit(receive, None)
        self.run_worker()
        with self.assertRaises(ssl.SSLError):
            future.result(timeout=4)
        self.assertEqual(names[-1], "mismatch.invalid")
        self.assertEqual(DeliveryAttempt.objects.last().outcome, "transport")

    def test_backoff_expiry_manual_retry_and_history_guards(self):
        initial = self.history()
        self.assertEqual(set(initial), set(EXAMPLES["initial"]))
        self.assertEqual(initial["attempts"], [])
        self.assertIsNone(initial["last"])
        self.error(
            self.post(self.owner, self.url_one + "/retry", request_id=key(), attempt="0"),
            409,
            "delivery_unavailable",
        )
        now = timezone.now()
        for i, (reply, delay) in enumerate(((408, 30), (429, 120), (503, 600), (503, None)), 1):
            with (
                patch.object(receiver, "send", return_value=reply),
                patch.object(timezone, "now", return_value=now),
            ):
                self.run_worker()
            row = Delivery.objects.get()
            self.assertEqual(row.next_at, now + timedelta(seconds=delay) if delay else None)
            self.assertEqual(row.status, "waiting" if delay else "failed")
            history = self.history()
            self.assertEqual(history["last"], history["attempts"][-1])
            self.assertEqual(history["last"]["http_status"], reply)
            self.assertFalse(history["last"]["uncertain"])
            self.assertEqual([a["number"] for a in history["attempts"]], list(range(1, i + 1)))
            if i == 1:
                retry = key()
                self.write(self.url_one + "/retry", attempt="1", request_id=retry)
            elif i == 2:
                self.write(self.url_one + "/retry", attempt="1", request_id=retry)
                self.error(
                    self.post(self.owner, self.url_one + "/retry", request_id=key(), attempt="1"),
                    409,
                    "delivery_unavailable",
                )
                self.assertEqual(Delivery.objects.get().next_at, row.next_at)
            now = row.next_at
        self.blocked("UPDATE hosting_delivery SET status='waiting',next_at=CURRENT_TIMESTAMP")
        self.blocked("UPDATE hosting_delivery SET body='{}'")
        self.blocked("UPDATE hosting_deliveryattempt SET outcome='transport'")
        self.blocked(
            "INSERT OR REPLACE INTO hosting_deliveryattempt SELECT * FROM hosting_deliveryattempt"
        )
        self.blocked("DELETE FROM hosting_deliveryattempt")
        self.open_issue()
        self.open_issue()
        later = Delivery.objects.get(pk=2).occurred_at
        with (
            patch.object(timezone, "now", return_value=later + delivery.WINDOW),
            patch.object(receiver, "send", return_value=500),
        ):
            self.run_worker()
        self.assertEqual(
            list(Delivery.objects.order_by("pk").values_list("status", "attempt_count")),
            [("failed", 4), ("failed", 0), ("failed", 1)],
        )

    def test_last_attempt_cannot_leave_the_delivery_sending(self):
        row = Delivery.objects.get()
        now = timezone.now()
        for number in range(1, 5):
            attempt = DeliveryAttempt.objects.create(delivery=row, number=number, started_at=now)
            if number < 4:
                DeliveryAttempt.objects.filter(pk=attempt.pk).update(
                    outcome="transport", result="waiting", finished_at=now, retry_at=now
                )
        self.blocked(
            """UPDATE OR IGNORE hosting_deliveryattempt SET outcome='transport',
                result='waiting',finished_at=CURRENT_TIMESTAMP,retry_at=CURRENT_TIMESTAMP
                WHERE number=4"""
        )
        attempt.refresh_from_db()
        self.assertEqual(attempt.outcome, "sending")

    def test_failure_skips_slow_hook_and_bounds_batch(self):
        self.open_issue()
        self.configure(self.target, dict(self.target, name="other", key=secrets.token_hex(32)))
        other = self.subscribe("issue.opened", "other")
        self.open_issue()
        with patch.object(receiver, "send", side_effect=[TimeoutError("private"), 204]) as send:
            self.run_worker(limit=2)
            self.assertEqual(
                [call.args[1].hook_id for call in send.call_args_list], [self.hook, other]
            )
        self.assertEqual(self.history()["last"]["outcome"], "timeout")
        self.assertTrue(self.history()["last"]["uncertain"])
        self.assertNotIn("private", json.dumps(self.history()))
        with (
            patch.object(delivery.time, "monotonic", side_effect=[0, 51]),
            patch.object(receiver, "send") as send,
        ):
            self.run_worker()
            send.assert_not_called()
        with delivery.exclusive(self.repo_row.pk):
            for command in (self.run_worker, self.disarm):
                with self.assertRaises(CommandError):
                    command()
        for limit in (0, 51):
            with self.assertRaises(CommandError):
                self.run_worker(limit)
        with patch.dict(os.environ, GIT_PLATFORM_DELIVERY=""), self.assertRaises(CommandError):
            self.run_worker()

    def test_recheck_each_send_and_invalid_configuration(self):
        self.open_issue()
        original = self.config.read_bytes()

        def outage(target, row):
            self.config.write_bytes(b"{")
            return 429

        with patch.object(receiver, "send", outage), self.assertRaises(CommandError):
            self.run_worker()
        self.assertEqual(self.history()["attempt_count"], 1)
        self.assertEqual(Delivery.objects.last().attempt_count, 0)
        self.error(
            self.post(self.owner, self.url_one + "/retry", request_id=key(), attempt="1"),
            409,
            "destination_changed",
        )
        self.config.write_bytes(original)
        self.write(self.url_one + "/retry", attempt="1")
        self.configure(dict(self.target, key=secrets.token_hex(32)))
        with patch.object(receiver, "send") as send:
            self.run_worker()
            send.assert_not_called()
        self.assertEqual(Delivery.objects.filter(status="stopped").count(), 2)
        self.error(
            self.post(self.owner, self.url_one + "/retry", request_id=key(), attempt="1"),
            409,
            "delivery_unavailable",
        )

    def test_interruption_during_outage_removal_and_disarm(self):
        with (
            patch.object(receiver, "send", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_worker()
        self.assertEqual(self.history()["status"], "sending")
        self.assertIsNone(self.history()["last"]["finished_at"])
        self.blocked("UPDATE hosting_delivery SET status='stopped'")
        self.blocked("UPDATE hosting_delivery SET attempt_count=0")
        self.blocked("UPDATE hosting_deliveryattempt SET number=2")
        self.config.write_text("private")
        with self.assertRaises(CommandError):
            self.run_worker()
        after = self.history()
        self.assertEqual(after["status"], "waiting")
        self.assertEqual(after["last"]["outcome"], "interrupted")
        self.assertTrue(after["last"]["uncertain"])
        self.assertIsNotNone(after["last"]["finished_at"])
        self.configure(self.target)
        self.write(self.url_one + "/retry", attempt="1")

        def removed(*args):
            self.write(f"{self.hooks}/{self.hook}/remove")
            self.assertEqual(self.history()["status"], "sending")
            raise KeyboardInterrupt

        with patch.object(receiver, "send", removed), self.assertRaises(KeyboardInterrupt):
            self.run_worker()
        self.run_worker()
        self.assertEqual(self.history()["status"], "stopped")
        self.assertEqual(self.history()["attempt_count"], 2)
        self.assertTrue(self.history()["last"]["uncertain"])
        self.subscribe()
        self.open_issue()
        self.open_issue()
        with (
            patch.object(receiver, "send", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_worker()
        self.assertIn("stopped 2", self.disarm())
        self.assertIn("stopped 0", self.disarm())
        self.assertFalse(Subscription.objects.filter(removed=False).exists())
        self.assertEqual(Audit.objects.filter(action="Remove subscription", actor=None).count(), 1)
        self.assertEqual(DeliveryAttempt.objects.last().outcome, "interrupted")
        self.open_issue()
        self.assertEqual(Delivery.objects.filter(status="stopped").count(), 3)
        with patch.object(receiver, "send") as send:
            self.run_worker()
            send.assert_not_called()

    def test_in_flight_removal_preserves_conclusive_outcome(self):
        for reply, status in ((204, "delivered"), (503, "stopped")):

            def remove(target, row, reply=reply):
                self.write(f"{self.hooks}/{row.hook_id}/remove")
                return reply

            with patch.object(receiver, "send", remove):
                self.run_worker()
            row = Delivery.objects.last()
            self.assertEqual(row.status, status)
            self.assertEqual(row.attempts.get().http_status, reply)
            if reply == 204:
                self.subscribe()
                self.open_issue()

    def test_incomplete_or_oversized_headers_never_succeed(self):
        for reply in (
            b"HTTP/1.1 204 OK\r\n",
            b"HTTP/1.1 204 OK\r\nX: " + b"a" * 32768 + b"\r\n\r\n",
            b"HTTP/1.1 204 OK\r\ninvalid\r\n\r\n",
        ):

            class Response:
                def __init__(self, data):
                    self.data = io.BytesIO(data)

                def settimeout(self, timeout):
                    pass

                def recv(self, size):
                    return self.data.read(size)

            with self.assertRaises(OSError):
                receiver.response(Response(reply), time.monotonic() + 1)

    def test_inactive_owner_and_commit_deadline(self):
        with (
            patch.object(delivery.time, "monotonic", side_effect=[0, 0, 0, 51]),
            patch.object(receiver, "send") as send,
        ):
            self.run_worker()
            send.assert_not_called()
        self.assertEqual(self.history()["last"]["outcome"], "interrupted")
        self.write(self.url_one + "/retry", attempt="1")
        owner = self.repo_row.owner
        owner.is_active = False
        owner.save(update_fields=["is_active"])
        self.write(self.issues, self.member, title="New", body="")
        with patch.object(receiver, "send") as send:
            self.run_worker()
            send.assert_not_called()
        self.assertEqual(Delivery.objects.filter(status="stopped").count(), 2)


class ProcessRecoveryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = root / "data"
        config = root / "targets.json"
        config.touch(mode=0o600)
        target = dict(
            name="events",
            generation=1,
            host="receiver.invalid",
            port=443,
            address="1.1.1.1",
            path="/events",
            key=secrets.token_hex(32),
        )
        config.write_text(json.dumps({"destinations": [target]}))

        def manage(*args, expected=0):
            result = subprocess.run(
                [sys.executable, "manage.py", *args],
                env=dict(
                    os.environ,
                    GIT_PLATFORM_DATA=str(data),
                    GIT_PLATFORM_DESTINATIONS=str(config),
                    GIT_PLATFORM_DELIVERY="1",
                ),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=20,
            )
            self.assertEqual(result.returncode, expected, result.stderr[-512:])
            return result

        self.manage = manage
        self.data = data
        manage("migrate", "--noinput")
        manage(
            "shell",
            "-c",
            """
from uuid import uuid4
from django.contrib.auth.models import User
from hosting.tests.base import client_for
User.objects.create(username="operator")
client = client_for("operator")
def post(path,**payload):
    response=client.post("/api/v1/repos"+path,data=payload,content_type="application/json")
    assert response.status_code==200,response.content
    return response.json()
for name in ("one","two"):
    pk=post("",name=name)["id"]
    path=f"/{pk}/integrations/hooks"
    target=client.get("/api/v1/repos"+path).json()["destinations"][0]
    post(path,**dict(target,generation="1",events="issue.opened",visibility="private",visibility_version="0",request_id=str(uuid4())))
    post(f"/{pk}/issues",title="Control",body="",request_id=str(uuid4()))
""",
        )

    def test_concurrent_write_does_not_lose_an_accepted_response(self):
        self.manage(
            "shell",
            "-c",
            """
import sqlite3, time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from django.core.management import call_command
from django.db import connection
from hosting import receiver
from hosting.models import Delivery
locked = Event()
def write(path):
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        locked.set()
        time.sleep(0.6)
def accepted(*args):
    assert not connection.in_atomic_block
    pool.submit(write, connection.settings_dict["NAME"])
    assert locked.wait(3)
    return 204
with ThreadPoolExecutor(1) as pool, patch.object(receiver, "send", accepted):
    call_command("deliver_events", "1")
row = Delivery.objects.get(hook__repo_id=1)
assert row.status == "delivered" and row.attempt_count == 1
assert row.attempts.get().http_status == 204
""",
        )

    def test_killed_worker_and_partial_disarm_survive_restart(self):
        manage = self.manage
        data = self.data
        manage(
            "shell",
            "-c",
            """
import os, socket
from unittest.mock import patch
from django.core.management import call_command
from django.db import connection
from hosting import receiver
def interrupt(*args):
    assert not connection.in_atomic_block
    os._exit(76)
with patch.object(socket.socket,"connect",side_effect=AssertionError),patch.object(receiver,"send",interrupt):
    call_command("deliver_events","1")
""",
            expected=76,
        )
        db = self.enterContext(closing(sqlite3.connect(data / "format-2/platform.sqlite3")))

        def statuses():
            return db.execute(
                "SELECT status,attempt_count FROM hosting_delivery ORDER BY id"
            ).fetchall()

        self.assertEqual(statuses(), [("sending", 1), ("waiting", 0)])
        with (data / ".delivery-2.lock").open("wb") as lock:
            os.fchmod(lock.fileno(), 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            failed = manage("disarm_deliveries", expected=1)
            self.assertIn(b"busy", failed.stderr)
            self.assertEqual(statuses(), [("stopped", 1), ("waiting", 0)])
        manage("disarm_deliveries")
        self.assertEqual(statuses(), [("stopped", 1), ("stopped", 0)])
        self.assertEqual(
            db.execute("SELECT outcome FROM hosting_deliveryattempt").fetchall(), [("interrupted",)]
        )
        self.assertEqual(
            db.execute(
                "SELECT count(*) FROM hosting_audit WHERE actor_id IS NULL AND action='Remove subscription'"
            ).fetchone(),
            (2,),
        )
