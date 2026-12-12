from unittest.mock import patch

from django.core.management import call_command

from hosting import code_search
from hosting.git import GitFailure
from hosting.models import Repository

from .base import git
from .test_discovery import API, DiscoveryCase
from .test_reviews import key

SEARCH = API + "/search/code"


class CodeSearchTests(DiscoveryCase):
    def search(self, q="first", mode="literal", client=None, **params):
        return (client or self.owner).get(SEARCH, {"q": q, "mode": mode, **params})

    def test_bracket_literals_are_not_repetitions_or_backreferences(self):
        self.file.write_text("21\n")
        self.push()
        for pattern in (r"[{2}]", r"[\1]", r"[]\1]", r"[[:alpha:]{2}]"):
            with self.subTest(pattern=pattern):
                response = self.search(pattern, "regex", repo=1, ref="fix/http")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["items"][0]["items"][0]["text"], "21")
        for pattern in (r"[ab]{2}", r"([[:alpha:]])\1", r"\[a{2}"):
            self.error(self.search(pattern, "regex"), 400, "invalid_input")

    def test_symbol_definition_boundaries(self):
        self.file.write_text(
            "export function* run() {}\nexport function run$suffix() {}\n"
            "export abstract class Runner {}\nexport async function *run() {}\n"
        )
        self.push()
        for symbol, lines in (("run", [1, 4]), ("Runner", [3])):
            with self.subTest(symbol=symbol):
                page = self.search(symbol, "symbol", repo=1, ref="fix/http").json()
                hits = page["items"][0]["items"]
                self.assertEqual([hit["line"] for hit in hits if hit["definition"]], lines)

    def test_empty_host_validation_and_process_failure(self):
        for q, mode in (
            ("[", "regex"),
            (r"(x)\1", "regex"),
            ("a{2,}", "regex"),
            ("foo$", "symbol"),
            ("2x", "symbol"),
            ("a b", "symbol"),
            (" ", "literal"),
            ("x", "guess"),
        ):
            self.error(self.search(q, mode, self.client), 400, "invalid_input")
        self.assertEqual(
            self.search("^$", "regex", self.client).json(), {"items": [], "next": None}
        )
        with patch("hosting.code_search.git", side_effect=GitFailure(128)) as run:
            self.error(self.search("[", "regex", self.client), 503, "service_unavailable")
            self.assertEqual(run.call_count, 2)
        self.error(self.search(repo="1", ref="main~1"), 400, "invalid_input")
        self.error(self.search(repo="1", ref="missing"), 404, "ref_not_found")
        self.error(self.search(repo="1", before="1"), 400, "invalid_input")
        self.error(self.search(ref="main"), 400, "invalid_input")

    def test_regex_blank_literal_symbol_and_fallback(self):
        self.file.write_text(
            "def run():\n  async def run():\nclass run:\nexport function run() {}\nexport class run {}\nrun()\nrunner()\n\n^$"
        )
        tip = self.push()
        self.assertEqual(self.search().json()["items"][0]["oid"], self.base)
        params = {"repo": "1", "ref": "fix/http"}
        row = self.search("run", "symbol", **params).json()["items"][0]
        self.assertEqual(row["oid"], tip)
        self.assertEqual([hit["definition"] for hit in row["items"]], [True] * 5 + [False])
        hits = self.search("^$", "regex", **params).json()["items"][0]["items"]
        self.assertEqual(hits, [{"path": "notes.txt", "line": 8, "text": ""}])
        git(self.bare, "update-ref", "-d", "refs/heads/main")
        row = self.search("^$").json()["items"][0]
        self.assertEqual(row["ref"], "fix/http")
        self.assertEqual(row["items"], [{"path": "notes.txt", "line": 9, "text": "^$"}])

    def test_page_ranking_byte_caps_and_cursor(self):
        self.publish()
        for i in range(2, 7):
            if i in (3, 5):
                self.assertEqual(
                    self.write(self.owner, self.url + "/forks", name=f"fork{i}").json(), {"id": i}
                )
            else:
                self.assertEqual(
                    self.post(self.owner, API + "/repos", name=f"repo{i}").json()["id"], i
                )
        self.file.write_bytes(b"first" + b"\x01" * 522000 + b"\n")
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "control")
        git(self.work, "push", str(self.bare.parent / "4.git"), "HEAD:refs/heads/main")
        response = self.search()
        page = response.json()
        self.assertEqual(
            [(r["repo"]["id"], r["status"]) for r in page["items"]],
            [(6, "empty"), (4, "too_large"), (2, "empty"), (5, "ok"), (3, "ok")],
        )
        self.assertEqual(page["next"], 2)
        self.assertLess(len(response.content), 8192)
        self.assertEqual(self.search(before=2).json()["items"][0]["repo"]["id"], 1)
        self.assertEqual(len(self.search(client=self.scoped()).json()["items"]), 1)
        with patch("hosting.code_search.READ_TIMEOUT", 0):
            self.assertEqual(
                [r["status"] for r in self.search().json()["items"]], ["unavailable"] * 5
            )
        with patch("hosting.code_search.PAGE_LIMIT", 32):
            self.error(self.search(), 413, "limit_exceeded")

    def test_unsupported_and_raw_limits_never_report_zero_matches(self):
        for content, status in (
            (b"first\xff", "unsupported"),
            (b"first\n" * 201, "too_large"),
            (b"first" * 110000, "too_large"),
        ):
            self.file.write_bytes(content)
            self.push()
            row = self.search(repo=1, ref="fix/http").json()["items"][0]
            self.assertEqual(
                (row["status"], row["ref"], row["oid"], row["items"]), (status, None, None, [])
            )

    def test_discard_temporary_private_revision_even_if_tip_and_access_revert(self):
        self.publish()
        scan = code_search.scan

        def delayed(*args):
            self.publish("private")
            self.file.write_text("sensitive result")
            oid = self.push()
            git(self.bare, "update-ref", "refs/heads/main", oid)
            row = scan(*args)
            self.assertEqual(row["items"][0]["text"], "sensitive result")
            git(self.bare, "update-ref", "refs/heads/main", self.base)
            self.publish()
            return row

        with patch("hosting.code_search.scan", delayed):
            for client, params in ((self.client, {}), (self.scoped(), {"repo": 1})):
                response = self.search("sensitive", client=client, **params)
                self.error(response, 503, "service_unavailable")
                self.assertNotIn(b"sensitive", response.content)
        self.assertEqual(Repository.objects.get().visibility_version, 5)

    def test_final_metadata_lookahead_and_permission_precedence(self):
        token = self.scoped()
        scan = code_search.scan

        def revoked(*args):
            row = scan(*args)
            call_command("revoke", "lab/relay", "alex")
            return row

        with patch("hosting.code_search.scan", revoked):
            self.error(self.search(client=token, repo=1), 404, "repository_not_found")
        action = key()
        self.publish(request_id=action)
        self.publish()
        self.publish(request_id=action)
        self.assertEqual(Repository.objects.get().visibility_version, 1)

        def renamed(*args):
            self.change("/rename", name="new")
            return scan(*args)

        with patch("hosting.code_search.scan", renamed):
            self.assertEqual(self.search().json()["items"][0]["repo"]["name"], "new")
        for i in range(5):
            self.post(self.owner, API + "/repos", name=f"extra{i}")

        def hide_lookahead(*args):
            Repository.objects.filter(pk=1).update(ready=False)
            return scan(*args)

        with patch("hosting.code_search.scan", hide_lookahead):
            self.error(self.search(), 503, "service_unavailable")

    def test_escaped_expression_and_credential_revocation_after_scan(self):
        self.assertEqual(self.search(r"\{2\}", "regex").json()["items"][0]["status"], "ok")
        scan = code_search.scan

        def revoke(*args):
            result = scan(*args)
            call_command("revoke_token", "lab")
            return result

        with patch("hosting.code_search.scan", revoke):
            self.error(self.search(), 401, "invalid_credentials")
