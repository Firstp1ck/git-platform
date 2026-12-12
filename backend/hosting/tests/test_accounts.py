import io
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.contrib.sessions.models import Session
from django.core.management import CommandError, call_command
from django.db import OperationalError
from django.test import Client
from django.utils import timezone

from hosting import credentials
from hosting.access import digest
from hosting.models import Receipt, Recovery, Throttle, Token

from .base import BackendCase
from .test_identity import EXAMPLES

TOKENS = "/api/v1/account/tokens"
RECOVERY = "/api/v1/account/recovery"
RECOVER = "/api/v1/recover"
LOGIN = "/api/v1/login"
SESSION = "/api/v1/session"
PASSWORD = "local-test"
NEW_PASSWORD = "new-test-password"


def bearer(token):
    return Client(HTTP_AUTHORIZATION="Bearer " + token, HTTP_HOST="127.0.0.1:8000")


def browser():
    client = Client(enforce_csrf_checks=True, HTTP_HOST="127.0.0.1:8000")
    client.defaults["HTTP_X_CSRFTOKEN"] = client.get(SESSION).json()["csrf"]
    return client


def sign_in(username="lab", password=PASSWORD):
    client = browser()
    response = client.post(
        LOGIN, data={"username": username, "password": password}, content_type="application/json"
    )
    client.defaults["HTTP_X_CSRFTOKEN"] = response.json()["csrf"]
    return client


def issuance(scope="read", **changes):
    return {
        "repo_id": "1",
        "scope": scope,
        "password": PASSWORD,
        "issuance_id": str(uuid4()),
        **changes,
    }


class AccountTests(BackendCase):
    def setUp(self):
        super().setUp()
        self.session = sign_in()

    def test_password_csrf_and_credential_priority(self):
        for route, data in [
            (TOKENS, issuance()),
            (RECOVERY, {"password": PASSWORD}),
            (TOKENS + "/1/revoke", {"password": PASSWORD}),
            (RECOVER, {"username": "lab", "code": "bad", "password": NEW_PASSWORD}),
        ]:
            self.error(self.post(self.owner, route, **data), 403, "forbidden")
            self.error(self.post(bearer("wrong"), route, **data), 401, "invalid_credentials")
            self.error(
                self.session.post(
                    route, data=data, content_type="application/json", HTTP_X_CSRFTOKEN="missing"
                ),
                403,
                "csrf_failed",
            )
        self.error(self.post(browser(), TOKENS, **issuance()), 401, "auth_required")
        self.error(
            self.post(self.session, TOKENS, **issuance(repo_id=1, password="wrong")),
            400,
            "invalid_input",
        )
        for route, data in [
            (TOKENS, issuance(repo_id="bad", scope="bad", issuance_id="bad", password="wrong")),
            (TOKENS + "/bad/revoke", {"password": "wrong"}),
            (TOKENS + "/2/revoke", {"password": "wrong"}),
            (RECOVERY, {"password": "wrong"}),
        ]:
            self.error(self.post(self.session, route, **data), 403, "invalid_password")
        self.assertEqual(self.session.get(SESSION).json()["user"], "lab")
        for change in (
            {"repo_id": "0"},
            {"repo_id": "01"},
            {"issuance_id": "bad"},
            {"scope": "account"},
        ):
            self.error(self.post(self.session, TOKENS, **issuance(**change)), 400, "invalid_input")
        self.error(
            self.post(self.session, TOKENS + "/bad/revoke", password=PASSWORD), 400, "invalid_input"
        )
        self.error(
            self.post(self.session, TOKENS + "/2/revoke", password=PASSWORD), 404, "not_found"
        )
        self.error(
            self.post(self.session, TOKENS + "/99/revoke", password=PASSWORD), 404, "not_found"
        )

    def test_issuance_scope_and_spent_ids(self):
        data = issuance()
        created = self.post(self.session, TOKENS, **data).json()
        secret = created.pop("token")
        self.assertRegex(secret, r"^[a-zA-Z0-9_-]{43}$")
        self.assertEqual(
            created, {"id": 3, "scope": "read", "repo_id": 1, "issuance_id": data["issuance_id"]}
        )
        self.assertEqual(
            self.owner.get(TOKENS).json(),
            {"items": [created, EXAMPLES["tokens"]["items"][1]], "next": None},
        )
        restricted = bearer(secret)
        self.assertEqual(restricted.get(self.url).json(), dict(EXAMPLES["read_token"], id=1))
        self.error(restricted.get(TOKENS), 403, "forbidden")
        self.error(self.post(restricted, TOKENS, **issuance()), 403, "forbidden")
        self.error(
            self.post(
                restricted, self.url + "/issues", title="Title", body="", request_id=str(uuid4())
            ),
            403,
            "forbidden",
        )
        self.error(self.post(self.session, TOKENS, **data), 409, "request_id_conflict")
        self.assertEqual(
            self.post(self.session, TOKENS + "/3/revoke", password=PASSWORD).json(), {"ok": True}
        )
        self.error(self.post(self.session, TOKENS, **data), 409, "request_id_conflict")
        self.error(restricted.get(self.url), 401, "invalid_credentials")
        self.assertEqual(Receipt.objects.count(), 0)
        self.assertFalse(Token.objects.filter(digest=digest(secret)).exists())
        alex = sign_in("alex")
        self.error(self.post(alex, TOKENS, **data), 404, "repository_not_found")
        self.error(self.post(alex, TOKENS, **issuance(repo_id="99")), 404, "repository_not_found")
        self.post(
            self.owner,
            self.url + "/visibility",
            visibility="public",
            confirm="lab/relay",
            request_id=str(uuid4()),
        )
        for scope in ("read", "write"):
            self.error(self.post(alex, TOKENS, **issuance(scope)), 403, "forbidden")
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.post(alex, TOKENS, **issuance("write")), 403, "forbidden")
        self.assertEqual(self.post(alex, TOKENS, **data).status_code, 200)
        call_command("revoke", "lab/relay", "alex")
        row = alex.get(TOKENS).json()["items"][0]
        self.assertEqual(row, dict(created, id=4))
        self.assertEqual(self.post(alex, TOKENS + "/4/revoke", password=PASSWORD).status_code, 200)

    def test_legacy_overflow_paging_and_cap_order(self):
        user = User.objects.get(username="lab")
        data = issuance()
        self.assertEqual(self.post(self.session, TOKENS, **data).status_code, 200)
        Token.objects.bulk_create([Token(user=user, digest=digest(str(i))) for i in range(999)])
        ids = []
        path = TOKENS
        while path:
            page = self.owner.get(path).json()
            self.assertLessEqual(len(page["items"]), 50)
            ids.extend(item["id"] for item in page["items"])
            if page["next"] is None:
                break
            self.assertEqual(page["next"], ids[-1])
            self.assertLessEqual(len(ids), 1000)
            path = TOKENS + "?before=" + str(page["next"])
        self.assertEqual(ids, [*range(1002, 2, -1), 1])
        with self.assertRaises(CommandError):
            call_command("issue_token", "lab")
        self.error(self.post(self.session, TOKENS, **data), 409, "request_id_conflict")
        extra = issuance()
        self.error(self.post(self.session, TOKENS, **extra), 413, "limit_exceeded")
        for pk in (1, 3):
            self.assertEqual(
                self.post(self.session, TOKENS + f"/{pk}/revoke", password=PASSWORD).status_code,
                200,
            )
        self.error(self.owner.get(self.url), 401, "invalid_credentials")
        self.assertEqual(self.post(self.session, TOKENS, **extra).status_code, 200)

    def test_single_use_recovery_revokes_tokens_and_sessions(self):
        second = sign_in()
        data = issuance("write")
        scoped = bearer(self.post(self.session, TOKENS, **data).json()["token"])
        old = self.post(self.session, RECOVERY, password=PASSWORD).json()["code"]
        output = io.StringIO()
        call_command("issue_recovery", "lab", stdout=output)
        code = output.getvalue().strip()
        self.assertEqual(Recovery.objects.get().digest, digest(code))
        self.assertNotEqual(old, code)
        fresh = browser()
        payload = {"username": "lab", "password": NEW_PASSWORD, "code": code}
        self.error(self.post(fresh, RECOVER, **dict(payload, code=old)), 401, "invalid_credentials")
        for password in ("short", " " * 12, "x" * 257):
            self.error(
                self.post(fresh, RECOVER, **dict(payload, password=password)), 400, "invalid_input"
            )
        with patch("django.contrib.auth.models.User.save", side_effect=OperationalError):
            self.error(self.post(fresh, RECOVER, **payload), 503, "service_unavailable")
        self.assertEqual(scoped.get(self.url).status_code, 200)
        self.assertEqual(self.post(fresh, RECOVER, **payload).json(), {"ok": True})
        self.error(self.post(fresh, RECOVER, **payload), 401, "invalid_credentials")
        for client in (fresh, self.session, second):
            self.assertIsNone(client.get(SESSION).json()["user"])
        for client in (self.owner, scoped):
            self.error(client.get(self.url), 401, "invalid_credentials")
        self.error(
            self.post(fresh, LOGIN, username="lab", password=PASSWORD), 401, "invalid_credentials"
        )
        updated = sign_in(password=NEW_PASSWORD)
        self.error(
            self.post(updated, TOKENS, **dict(data, password=NEW_PASSWORD)),
            409,
            "request_id_conflict",
        )
        self.assertEqual(updated.get(TOKENS).json(), {"items": [], "next": None})
        self.assertFalse(Recovery.objects.exists())
        self.assertFalse(Receipt.objects.exists())

    def test_session_rechecked_after_confirmation(self):
        confirm = credentials.confirm

        def expire(actor, password):
            confirm(actor, password)
            Session.objects.filter(pk=actor.session_key).delete()

        with patch("hosting.credentials.confirm", expire):
            self.error(self.post(self.session, TOKENS, **issuance()), 401, "auth_required")
        self.assertEqual(Token.objects.count(), 2)

    def test_shared_window_counts_failures_and_reservations(self):
        anon = browser()
        for _ in range(2):
            self.error(
                self.post(anon, LOGIN, username="lab", password="bad"), 401, "invalid_credentials"
            )
            self.error(
                self.post(anon, RECOVER, username="lab", password=NEW_PASSWORD, code="bad"),
                401,
                "invalid_credentials",
            )
        self.error(self.post(self.session, RECOVERY, password="bad"), 403, "invalid_password")
        start = Throttle.objects.get().started
        for seconds, remaining in ((0, 60), (32.8, 28), (59.9, 1)):
            with patch(
                "hosting.credentials.timezone.now", return_value=start + timedelta(seconds=seconds)
            ):
                response = self.post(self.session, RECOVERY, password=PASSWORD)
                self.error(response, 429, "rate_limited")
                self.assertEqual(response["Retry-After"], str(remaining))
        with patch("hosting.credentials.timezone.now", return_value=start + timedelta(seconds=60)):
            self.assertEqual(self.post(self.session, RECOVERY, password=PASSWORD).status_code, 200)
        self.assertEqual(Throttle.objects.get().attempts, 0)
        for _ in range(5):
            self.error(
                self.post(anon, LOGIN, username="unknown", password="bad"),
                401,
                "invalid_credentials",
            )
        self.error(self.post(anon, LOGIN, username="unknown", password="bad"), 429, "rate_limited")

    def test_late_success_cannot_release_next_window(self):
        start = timezone.now()
        with patch("hosting.credentials.timezone.now", return_value=start):
            old = credentials.reserve("lab")
            for _ in range(4):
                credentials.reserve("lab")
            self.error(self.post(self.session, RECOVERY, password=PASSWORD), 429, "rate_limited")
        with patch("hosting.credentials.timezone.now", return_value=start + timedelta(seconds=61)):
            credentials.reserve("lab")
            credentials.release(old)
            self.assertEqual(Throttle.objects.get().attempts, 1)

    def test_password_change_during_login_denies_old_password(self):
        code = self.post(self.session, RECOVERY, password=PASSWORD).json()["code"]
        login_user = credentials.login_user

        def rotate(username, password):
            candidate = login_user(username, password)
            credentials.recover_account(username, code, NEW_PASSWORD)
            return candidate

        client = browser()
        with patch("hosting.credentials.login_user", rotate):
            self.error(
                self.post(client, LOGIN, username="lab", password=PASSWORD),
                401,
                "invalid_credentials",
            )
        self.assertIsNone(client.get(SESSION).json()["user"])
        self.assertEqual(sign_in(password=NEW_PASSWORD).get(self.url).status_code, 200)
