from unittest.mock import patch

from django.core.management import call_command

from hosting.browse import refs
from hosting.errors import PREVIEW_LIMIT

from .base import git
from .test_reviews import ReviewCase


class SearchTests(ReviewCase):
    def search(self, query, ref="fix/http"):
        return self.member.get(self.url + "/search", {"ref": ref, "q": query})

    def test_literal_search_preserves_paths_lines_and_order(self):
        pattern = "-[a-Z]*"
        odd = "a:path\twith\nnewline"
        (self.work / odd).write_text(f"{pattern} {pattern}\r\nno\n{pattern}")
        (self.work / "binary").write_bytes(b"\x00" + pattern.encode())
        (self.work / "last").write_text(pattern + "\n")
        tip = self.push()
        self.assertEqual(
            self.search(pattern).json(),
            {
                "oid": tip,
                "items": [
                    {"path": odd, "line": 1, "text": pattern + " " + pattern + "\r"},
                    {"path": odd, "line": 3, "text": pattern},
                    {"path": "last", "line": 1, "text": pattern},
                ],
            },
        )
        self.assertEqual(self.search(pattern, "main").json(), {"oid": self.base, "items": []})
        self.assertEqual(self.search("AFTER").json(), {"oid": tip, "items": []})
        self.error(self.search("test", "unknown"), 404, "ref_not_found")
        self.error(self.search("test", "main~1"), 400, "invalid_input")
        call_command("revoke", "lab/relay", "alex")
        self.error(self.search("test", "unknown"), 404, "repository_not_found")

    def test_captured_tip_and_failure_are_distinct_from_no_matches(self):
        def move_after_read(*args):
            tips = refs(*args)
            git(self.bare, "update-ref", "refs/heads/fix/http", self.base)
            return tips

        with patch("hosting.browse.refs", move_after_read):
            self.assertEqual(
                self.search("after").json(),
                {
                    "oid": self.head,
                    "items": [{"path": "notes.txt", "line": 2, "text": "after"}],
                },
            )
        self.assertEqual(self.search("after").json(), {"oid": self.base, "items": []})
        with patch("hosting.browse.refs", return_value={"fix/http": "1" * 40}):
            self.error(self.search("after"), 503, "service_unavailable")

    def test_query_validation_and_match_limits(self):
        for query in ("", "   ", "\r", "a\nb", "\0", "😄" * 201):
            self.error(self.search(query), 400, "invalid_input")
        self.assertEqual(self.search("😄" * 200).status_code, 200)
        for params in (
            "q=x",
            "ref=main",
            "ref=main&q=x&q=y",
            "ref=main&q=x&extra=x",
            "ref=main&q=%FF",
            "ref=main&q=%2",
            "ref=main&q=x&&",
        ):
            self.error(self.member.get(self.url + "/search?" + params), 400, "invalid_input")
        self.file.write_text("match\n" * 200)
        self.push()
        self.assertEqual(len(self.search("match").json()["items"]), 200)
        self.file.write_text("match\n" * 201)
        self.push()
        self.error(self.search("match"), 413, "limit_exceeded")
        header = b"0" * 40 + b":notes.txt\0" + b"1\0"
        self.file.write_bytes(b"z" * (PREVIEW_LIMIT - len(header) - 1) + b"\n")
        self.push()
        self.assertEqual(self.search("z").status_code, 200)
        self.file.write_bytes(b"z" * (PREVIEW_LIMIT - len(header)) + b"\n")
        self.push()
        self.error(self.search("z"), 413, "limit_exceeded")

    def test_non_utf8_names_and_matches(self):
        self.file.write_bytes(b"bad line \xff\ngood line\n")
        (self.work / "\udcff").write_bytes(b"bad path")
        self.push()
        self.error(self.search("bad line"), 400, "invalid_input")
        self.error(self.search("bad path"), 400, "invalid_input")
        self.assertEqual(
            self.search("good line").json()["items"],
            [{"path": "notes.txt", "line": 2, "text": "good line"}],
        )

    def test_missing_branch_is_distinct_from_non_utf8_descendant(self):
        git(self.bare, "update-ref", b"refs/heads/archive/\xff", self.head)
        self.error(self.search("after", "archive"), 404, "ref_not_found")
        self.error(self.member.get(self.url + "/branches"), 400, "invalid_input")
