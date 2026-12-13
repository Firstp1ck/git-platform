from unittest.mock import patch

from hosting import browse
from hosting.errors import PREVIEW_LIMIT, Unavailable
from hosting.models import Repository, Token

from .base import git
from .test_discovery import DiscoveryCase


class OverviewTests(DiscoveryCase):
    def setUp(self):
        super().setUp()
        self.path = self.url + "/overview?ref=fix/http"

    def show(self):
        result = self.owner.get(self.path)
        self.assertEqual(result.status_code, 200, result.content[:300])
        return result.json()

    def test_entry_priority_symlinks_and_fallback(self):
        self.assertIsNone(self.show()["readme"])
        (self.work / "README.md").symlink_to("notes.txt")
        (self.work / "README").mkdir()
        (self.work / "README/example").write_text("ignored")
        self.push()
        with patch("hosting.browse.preview", side_effect=AssertionError):
            self.assertEqual(
                self.show()["readme"], {"name": "README.md", "text": None, "kind": "unsupported"}
            )
        for name in ("Readme.md", "ReadMe.md", "README.txt"):
            (self.work / name).write_text(name)
        self.push()
        self.assertEqual(self.show()["readme"]["name"], "README.txt")
        (self.work / "README.txt").unlink()
        self.push()
        self.assertEqual(self.show()["readme"]["name"], "ReadMe.md")
        with patch("hosting.browse.preview", side_effect=Unavailable("Test")):
            result = self.show()
        self.assertEqual(
            result["readme"], {"name": "ReadMe.md", "kind": "unavailable", "text": None}
        )
        self.assertIn({"name": "notes.txt", "kind": "blob"}, result["items"])

    def test_one_commit_across_a_concurrent_push(self):
        name = self.work / "README.md"
        text = "# Title\n\n\t<x>\n"
        name.write_text(text)
        (self.work / "README").write_text("fallback")
        previous = self.push()
        preview = browse.preview

        def move(*args, **kwargs):
            name.write_text("changed")
            (self.work / "new").touch()
            self.push()
            return preview(*args, **kwargs)

        with patch("hosting.browse.preview", move):
            result = self.show()
        self.assertEqual(result["oid"], previous)
        self.assertNotIn("new", [r["name"] for r in result["items"]])
        self.assertEqual(result["readme"], {"name": "README.md", "kind": "text", "text": text})
        self.assertEqual(self.show()["readme"]["text"], "changed")
        self.assertEqual(self.show()["oid"], git(self.bare, "rev-parse", "fix/http"))

    def test_previews_and_encoded_budget(self):
        name = self.work / "README.md"
        for data, kind in (
            (b"\0", "binary"),
            (b"\xff", "unsupported"),
            (b"a" * (PREVIEW_LIMIT + 1), "too_large"),
        ):
            name.write_bytes(data)
            self.push()
            self.assertEqual(
                self.show()["readme"], {"name": "README.md", "kind": kind, "text": None}
            )
        name.write_text("🌱" * 200)
        self.push()
        with patch("hosting.distribution.OVERVIEW_LIMIT", 1000):
            self.assertEqual(self.show()["readme"]["kind"], "too_large")
        with patch("hosting.distribution.OVERVIEW_LIMIT", 100):
            self.error(self.owner.get(self.path), 413, "limit_exceeded")
        self.error(self.owner.get(self.url + "/overview?ref=missing"), 404, "ref_not_found")
        self.error(self.owner.get(self.path + "&path="), 400, "invalid_input")
        self.error(self.owner.get(self.path + "&ref=main"), 400, "invalid_input")

    def test_visibility_and_identity_before_success_or_failure(self):
        (self.work / "README").write_text("was public")
        self.push()
        self.publish()

        def hide(*args, **kwargs):
            Repository.objects.update(visibility="private")
            return {"kind": "text", "text": "secret"}

        with patch("hosting.browse.preview", hide):
            self.error(self.client.get(self.path), 401, "auth_required")
            self.publish()
            self.error(self.owner.get(self.path), 503, "service_unavailable")

        def revoke(*args, **kwargs):
            Token.objects.all().delete()
            raise Unavailable("Test")

        with patch("hosting.browse.branch_tip", revoke):
            self.error(self.owner.get(self.path), 401, "invalid_credentials")
