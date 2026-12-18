import json
import tempfile
import uuid
from unittest.mock import patch

from test_gp import FIXTURES, REPOS, TOKEN, Handler, LoopbackCase

EXAMPLES = json.loads((FIXTURES / "actions.json").read_text())
PAGE = EXAMPLES["cache_list"]
ENTRY = PAGE["items"][0]
TOTALS = EXAMPLES["cache_usage"]
BODY = EXAMPLES["cache_delete_request"]
RECEIPT = EXAMPLES["cache_deleted"]
CACHES = REPOS + "/7/actions/caches"
LIST = ["actions", "cache", "list", "7"]
USAGE = ["actions", "cache", "usage", "7"]
DELETE = ["actions", "cache", "delete", "7", "1", "--confirm"]
RETRY = [*DELETE, "--request-id", BODY["request_id"]]


class ActionsCaches(LoopbackCase):
    def check_request(self, method, path, query=None, body=None):
        verb, target, params, headers, sent = self.server.calls[-1]
        self.assertEqual((verb, target, params, sent), (method, path, query or {}, body))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)

    def test_member_reads(self):
        for args, path, reply in ((LIST, CACHES, PAGE), (USAGE, CACHES + "/usage", TOTALS)):
            self.assertEqual(json.loads(self.invoke(args, reply, machine=True).stdout), reply)
            self.check_request("GET", path)
        result = self.invoke(LIST, PAGE)
        for field in (
            "key",
            "scope",
            "version",
            "finalized_at",
            "used_at",
            "expires_at",
            "protected_until",
        ):
            self.assertIn(ENTRY[field], result.stdout)
        for part in ("Cache 1", "772 bytes", "Protected: yes", "Expired: no"):
            self.assertIn(part, result.stdout)
        empty = self.invoke([*LIST, "--before", "1"], {"items": [], "next": None})
        self.check_request("GET", CACHES, {"before": ["1"]})
        self.assertIn("No cache entries", empty.stdout)
        usage = self.invoke(USAGE, TOTALS)
        for part in (
            "Stored entries: 1, 772 bytes",
            "Open reservations: 1, 67108864 bytes",
            "Entry limit: 67108864 bytes",
            "Repository limit: 512 entries, 1073741824 bytes",
            "Installation limit: 8589934592 bytes",
        ):
            self.assertIn(part, usage.stdout)

    def test_terminal_controls_and_whitespace_keys(self):
        row = dict(ENTRY, id=2, key=" \n\x1b[2J\u202e", scope="refs/tags/v\u202e")
        page = {"items": [row, dict(ENTRY, key=" \t", protected=False, expired=True)], "next": None}
        self.assertEqual(json.loads(self.invoke(LIST, page, machine=True).stdout), page)
        result = self.invoke(LIST, page)
        for char in ("\x1b", "\u202e", "\t"):
            self.assertNotIn(char, result.stdout)
        for part in (r"\n\x1b[2J\u202e", r"refs/tags/v\u202e", r"\t", "Expired: yes"):
            self.assertIn(part, result.stdout)

    def test_named_account_page_and_retry(self):
        identity = json.loads((FIXTURES / "tooling.json").read_text())["identity"]
        env = {
            "HOME": self.enterContext(tempfile.TemporaryDirectory()),
            "GIT_PLATFORM_TOKEN_WORK": TOKEN,
        }
        self.invoke(
            ["account", "add", "WORK", "--user", identity["user"], "--origin", self.origin],
            identity,
            **env,
        )
        account = ["--account", "WORK"]
        self.invoke([*account, *DELETE], dict(identity, user="other"), calls=1, exit_code=2, **env)
        self.check_request("GET", "/api/v1/account/identity")
        result = self.invoke(
            [*account, *LIST, "--before", "3"],
            identity,
            followups=[(200, dict(PAGE, next=1))],
            calls=2,
            **env,
        )
        self.check_request("GET", CACHES, {"before": ["3"]})
        self.assertIn("gp --account WORK actions cache list 7 --before 1", result.stdout)
        result = self.invoke(
            [*account, *RETRY], identity, followups=[(200, {})], calls=2, exit_code=3, **env
        )
        self.check_request("POST", CACHES + "/1/delete", body=BODY)
        self.assertIn("Keep --account WORK and GIT_PLATFORM_TOKEN_WORK", result.stderr)

        class KeepAlive(Handler):
            protocol_version = "HTTP/1.1"

        def disconnect(handler, status):
            handler.close_connection = True

        with patch.object(self.server, "RequestHandlerClass", KeepAlive):
            self.invoke(
                [*account, *USAGE],
                identity,
                followups=[(None, disconnect)],
                calls=2,
                exit_code=3,
                **env,
            )
            self.check_request("GET", CACHES + "/usage")

    def test_lost_reply_and_explicit_replay_after_key_reuse(self):
        result = self.invoke(DELETE, status=None, machine=True, exit_code=3)
        notice, error = map(json.loads, result.stderr.splitlines())
        request_id = notice["request_id"]
        self.assertEqual(uuid.UUID(request_id).version, 4)
        self.check_request("POST", CACHES + "/1/delete", body={"request_id": request_id})
        for part in ("cache 1", "repository 7", "slow future jobs"):
            self.assertIn(part, notice["warning"])
        for part in (
            "Outcome unknown",
            "--request-id " + request_id,
            "server",
            "account",
            "repository",
            "cache ID",
        ):
            self.assertIn(part, error["detail"])
        replacement = self.invoke(LIST, dict(PAGE, items=[dict(ENTRY, id=2)]))
        self.assertIn("Cache 2", replacement.stdout)
        result = self.invoke([*DELETE, "--request-id", request_id], RECEIPT)
        self.check_request("POST", CACHES + "/1/delete", body={"request_id": request_id})
        self.assertIn("receipt for cache 1", result.stdout)
        self.assertEqual(json.loads(self.invoke(RETRY, RECEIPT, machine=True).stdout), RECEIPT)
        self.check_request("POST", CACHES + "/1/delete", body=BODY)

    def test_invalid_success_never_prints_even_the_first_entry(self):
        first = dict(ENTRY, id=2, key="private-first")
        for change in (
            {"id": 2},
            {"id": True},
            {"key": ""},
            {"key": "a,b"},
            {"key": "x" * 513},
            {"scope": "main"},
            {"version": "x" * 64},
            {"size": 0},
            {"size": 67108865},
            {"protected": 1},
            {"expired": True},
            {"finalized_at": "yesterday"},
            {"used_at": None},
            {"expires_at": ENTRY["used_at"]},
            {"protected_until": False},
            {"signed_download_url": "private-url"},
            {"token": "private-token"},
            {"archive": "private-bytes"},
            {"job": 3},
        ):
            with self.subTest(change=change):
                page = dict(PAGE, items=[first, dict(ENTRY, **change)])
                for machine in (False, True):
                    result = self.invoke(LIST, page, machine=machine, exit_code=3)
                    self.assertNotIn("private-", result.stderr)
        for args, reply in (
            (LIST, dict(PAGE, next=2)),
            (LIST, dict(PAGE, url="private-url")),
            ([*LIST, "--before", "1"], PAGE),
            (USAGE, dict(TOTALS, reserved_count=True)),
            (USAGE, dict(TOTALS, stored_bytes=-1)),
            (USAGE, dict(TOTALS, reserved_bytes=0)),
            (USAGE, dict(TOTALS, entry_limit_bytes=0)),
            (USAGE, dict(TOTALS, path="private-path")),
            (USAGE, {}),
        ):
            result = self.invoke(args, reply, machine=True, exit_code=3)
            self.assertNotIn("private-", result.stderr)

    def test_invalid_receipt_is_uncertain(self):
        for reply in (
            {"id": True},
            {"id": 2},
            {"id": "1"},
            {"id": 1.0},
            {},
            b'{"id":1,"id":1}',
            dict(RECEIPT, token="private-token"),
        ):
            result = self.invoke(RETRY, reply, exit_code=3)
            self.assertIn("Outcome unknown", result.stderr)
            self.assertIn(BODY["request_id"], result.stderr)
            self.assertNotIn("private-token", result.stderr)

    def test_refusals(self):
        for args, status, code, hint in (
            (LIST, 403, "forbidden", "membership"),
            (USAGE, 404, "not_found", "Older servers"),
            (RETRY, 403, "forbidden", "administrator"),
            (RETRY, 404, "not_found", "already removed"),
            (RETRY, 409, "actions_cache_in_use", "gp actions cache list 7"),
            (RETRY, 409, "request_id_conflict", "original command"),
        ):
            error = {"code": code, "detail": "Refused\x1b[2J" + TOKEN}
            result = self.invoke(args, error, status=status, exit_code=1)
            self.assertIn(hint, result.stderr)
            self.assertNotIn("\x1b", result.stderr)

    def test_local_refusals(self):
        for args in (
            DELETE[:-1],
            [*DELETE, "--confirm"],
            [*DELETE[:-1], "--conf"],
            [*DELETE[:4], "dependencies", "--confirm"],
            [*DELETE[:4], "01", "--confirm"],
            [*DELETE, "--request-id", "invalid"],
            [*LIST, "--before", "0"],
            [*USAGE, "--before", "1"],
            ["--anonymous", *DELETE],
        ):
            self.invoke(args, exit_code=2)
