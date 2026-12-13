from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command

from hosting.browse import refs
from hosting.errors import LIST_LIMIT, PREVIEW_LIMIT
from hosting.models import Comment, Pull

from .base import BackendCase, git


def key():
    return str(uuid4())


class ReviewCase(BackendCase):
    def setUp(self):
        super().setUp()
        self.work = self.root / "working"
        git(self.root, "init", "-b", "main", str(self.work))
        self.file = self.work / "notes.txt"
        self.file.write_text("first\nbefore\nlast\n")
        self.base = self.push()
        git(self.work, "switch", "-c", "fix/http")
        self.file.write_text("first\nafter\nlast\n")
        self.head = self.push()
        call_command("grant", "lab/relay", "alex", "reader")
        self.pulls = self.url + "/pulls"
        self.detail = self.pulls + "/1"
        self.request = {
            "base": "main",
            "head": "fix/http",
            "title": "Update notes",
            "body": "",
            "request_id": key(),
        }
        self.tips = {"base_oid": self.base, "head_oid": self.head}
        self.comment = {
            "body": "Good change",
            "request_id": self.request["request_id"],
            **self.tips,
        }

    def push(self):
        git(self.work, "add", "-A")
        git(self.work, "commit", "--allow-empty", "-m", "test")
        git(self.work, "push", str(self.bare), "HEAD")
        return git(self.work, "rev-parse", "HEAD")

    def create(self):
        result = self.post(self.owner, self.pulls, **self.request)
        self.assertEqual(result.status_code, 200, result.content)
        return result.json()

    def patch(self, path="notes.txt", tips=None):
        return self.member.get(self.detail + "/patch", {"path": path, **(tips or self.tips)})


class ReviewTests(ReviewCase):
    def test_complete_review_and_replay(self):
        pull = self.create()
        self.assertEqual(
            pull,
            {
                **{k: v for k, v in self.request.items() if k != "request_id"},
                "number": 1,
                "author": "lab",
                "state": "open",
                "created_at": pull["created_at"],
            },
        )
        self.assertTrue(pull["created_at"].endswith("Z"))
        self.assertEqual(self.member.get(self.pulls).json(), {"items": [pull]})
        self.assertEqual(
            self.member.get(self.detail + "/files").json(),
            {"revision": {**self.tips, "merge_base_oid": self.base}, "files": ["notes.txt"]},
        )
        patch = self.patch().json()
        expected = (Path(__file__).resolve().parents[3] / "wiki/fixtures/change.diff").read_text()
        self.assertEqual(patch["kind"], "text")
        self.assertEqual(
            "".join(
                line for line in patch["text"].splitlines(True) if not line.startswith("index ")
            ),
            expected,
        )
        self.error(self.patch("missing"), 404, "path_not_found")
        self.error(self.patch("../outside"), 404, "path_not_found")
        url = self.detail + "/comments"
        saved = self.post(self.member, url, **self.comment).json()
        self.assertEqual(
            saved,
            {
                "id": 1,
                "author": "alex",
                "body": "Good change",
                **self.tips,
                "created_at": saved["created_at"],
            },
        )
        other = self.post(self.owner, url, **self.comment).json()
        self.assertEqual(other["author"], "lab")
        self.file.write_text("new tip")
        self.push()
        self.assertEqual(self.post(self.member, url, **self.comment).json(), saved)
        self.assertEqual(self.member.get(self.detail).json(), {**pull, "comments": [saved, other]})
        self.error(self.patch("unknown"), 409, "revision_changed")
        self.error(
            self.post(self.member, url, **{**self.comment, "body": "different"}),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.member, url, **{**self.comment, "request_id": key()}),
            409,
            "revision_changed",
        )
        self.assertEqual(Comment.objects.count(), 2)
        call_command("revoke", "lab/relay", "alex")
        self.error(self.post(self.member, url, **self.comment), 404, "repository_not_found")
        self.error(self.member.get(self.detail), 404, "repository_not_found")
        self.assertEqual(self.owner.get(self.detail).json()["comments"], [saved, other])

    def test_concurrent_retry_during_a_push(self):
        self.create()
        url = self.detail + "/comments"
        saved = []

        def push_between_lookup_and_git_read(*args):
            # Let the first request finish while the retry is about to read refs.
            with patch("hosting.reviews.refs", refs):
                saved.append(self.post(self.member, url, **self.comment).json())
            self.file.write_text("a newer revision")
            self.push()
            return refs(*args)

        with patch("hosting.reviews.refs", push_between_lookup_and_git_read):
            retry = self.post(self.member, url, **self.comment)
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(retry.json(), saved[0])
        self.assertEqual(self.owner.get(self.detail).json()["comments"], saved)

    def test_target_and_actor_scoping(self):
        pull = self.create()
        self.assertEqual(self.create(), pull)
        self.error(
            self.post(self.owner, self.pulls, **{**self.request, "title": "another"}),
            409,
            "request_id_conflict",
        )
        other = self.post(self.owner, "/api/v1/repos", name="empty").json()
        self.error(
            self.post(self.owner, f"/api/v1/repos/{other['id']}/pulls", **self.request),
            409,
            "request_id_conflict",
        )
        call_command("grant", "lab/relay", "alex", "writer")
        second = self.post(self.member, self.pulls, **self.request).json()
        self.assertEqual(second["number"], 2)
        self.assertEqual(second["author"], "alex")
        self.post(self.member, self.detail + "/comments", **self.comment)
        self.error(
            self.post(self.member, self.pulls + "/99/comments", **self.comment),
            409,
            "request_id_conflict",
        )
        self.error(
            self.post(self.member, self.pulls + "/2/comments", **self.comment),
            409,
            "request_id_conflict",
        )
        call_command("grant", "lab/relay", "alex", "reader")
        self.error(self.post(self.member, self.pulls, **self.request), 403, "forbidden")

    def test_missing_and_unrelated_branches_preserve_discussion(self):
        pull = self.create()
        url = self.detail + "/comments"
        saved = self.post(self.member, url, **self.comment).json()
        git(self.bare, "branch", "-D", "fix/http")
        for stage in ("deleted", "unrelated"):
            if stage == "unrelated":
                git(self.work, "switch", "--orphan", "unrelated")
                self.file.write_text("unrelated")
                unrelated = self.push()
                git(self.bare, "branch", "fix/http", unrelated)
            self.assertEqual(self.create(), pull)
            self.assertEqual(self.post(self.member, url, **self.comment).json(), saved)
            self.assertEqual(self.owner.get(self.detail).json(), {**pull, "comments": [saved]})
            self.error(self.owner.get(self.detail + "/files"), 409, "comparison_unavailable")
            self.error(self.patch(), 409, "comparison_unavailable")
            self.error(
                self.post(self.member, url, **{**self.comment, "request_id": key()}),
                409,
                "comparison_unavailable",
            )

    def test_moving_base_and_empty_comparison(self):
        self.create()
        git(self.work, "switch", "main")
        (self.work / "elsewhere").write_text("another change")
        new_base = self.push()
        self.error(self.patch(), 409, "revision_changed")
        self.error(
            self.post(self.member, self.detail + "/comments", **self.comment),
            409,
            "revision_changed",
        )
        tips = {**self.tips, "base_oid": new_base}
        self.assertEqual(
            self.member.get(self.detail + "/files").json(),
            {"revision": {**tips, "merge_base_oid": self.base}, "files": ["notes.txt"]},
        )
        self.assertEqual(self.patch(tips=tips).json()["kind"], "text")
        git(self.bare, "update-ref", "refs/heads/main", self.head)
        self.assertEqual(self.member.get(self.detail + "/files").json()["files"], [])
        updated = {**self.comment, "base_oid": self.head}
        self.assertEqual(
            self.post(self.member, self.detail + "/comments", **updated).json()["base_oid"],
            self.head,
        )
        self.error(
            self.post(self.owner, self.pulls, **{**self.request, "request_id": key()}),
            400,
            "invalid_input",
        )

    def test_submission_limits(self):
        for change in (
            {"title": "  "},
            {"title": "😄" * 201},
            {"body": "x" * 16001},
            {"request_id": "bad"},
            {"head": "main"},
            {"base": "main~1"},
            {"head": "*"},
        ):
            self.error(
                self.post(self.owner, self.pulls, **{**self.request, **change}),
                400,
                "invalid_input",
            )
        self.error(
            self.post(self.owner, self.pulls, **{**self.request, "base": "missing"}),
            404,
            "ref_not_found",
        )
        self.request.update(title="😄" * 200, body="x" * 16000)
        self.create()
        url = self.detail + "/comments"
        for change in ({"body": "\n "}, {"body": "😄" * 16001}, {"base_oid": "HEAD"}):
            self.error(
                self.post(self.member, url, **{**self.comment, **change}), 400, "invalid_input"
            )
        self.assertEqual(self.post(self.member, url, **self.comment).status_code, 200)
        first = Comment.objects.get()
        Comment.objects.bulk_create(
            [
                Comment(
                    pull_id=first.pull_id,
                    author_id=first.author_id,
                    request_id=key(),
                    body="ok",
                    **self.tips,
                )
                for _ in range(LIST_LIMIT - 1)
            ]
        )
        self.error(
            self.post(self.member, url, **{**self.comment, "request_id": key()}),
            413,
            "limit_exceeded",
        )
        self.assertEqual(self.post(self.member, url, **self.comment).status_code, 200)
        self.assertEqual(len(self.member.get(self.detail).json()["comments"]), LIST_LIMIT)
        Pull.objects.bulk_create(
            [
                Pull(
                    number=i,
                    repo_id=self.repo["id"],
                    author_id=first.author_id,
                    **{**self.request, "body": "", "request_id": key()},
                )
                for i in range(2, LIST_LIMIT + 1)
            ]
        )
        self.error(
            self.post(self.owner, self.pulls, **{**self.request, "request_id": key()}),
            413,
            "limit_exceeded",
        )

    def test_literal_paths_and_formats(self):
        (self.work / "src").mkdir()
        for name, content in {
            "src/*": b"literal",
            "src/other": b"hidden",
            "src/:config": b"value",
            "image": b"\0abc",
            "huge": b"a" * (PREVIEW_LIMIT + 1),
            "invalid": b"\xff",
        }.items():
            (self.work / name).write_bytes(content)
        (self.work / "link").symlink_to("/etc/passwd")
        self.tips["head_oid"] = self.push()
        self.create()

        def get(view, path, ref="fix/http"):
            return self.member.get(self.url + "/" + view, {"ref": ref, "path": path})

        self.assertEqual(
            get("tree", "src").json(),
            {
                "oid": self.tips["head_oid"],
                "items": [{"kind": "blob", "name": n} for n in ("*", ":config", "other")],
            },
        )
        self.assertEqual(get("blob", "src/*").json()["text"], "literal")
        self.assertEqual(get("blob", "src/:config").json()["text"], "value")
        self.assertEqual(get("blob", "notes.txt", "main").json()["text"], "first\nbefore\nlast\n")
        self.assertNotIn("hidden", self.patch("src/*").json()["text"])
        for path, kind in (
            ("image", "binary"),
            ("huge", "too_large"),
            ("link", "unsupported"),
            ("invalid", "unsupported"),
        ):
            expected = {"kind": kind, "text": None}
            self.assertEqual(get("blob", path).json(), {**expected, "oid": self.tips["head_oid"]})
            self.assertEqual(self.patch(path).json(), expected)
        for ref in (
            "main^",
            "main:path",
            "refs/heads/main",
            "HEAD",
            self.head,
            "--all",
            "fix/*",
            "../main",
        ):
            self.assertIn(get("tree", "", ref).status_code, (400, 404))
        for path in ("../HEAD", "/etc/passwd", "src/../notes.txt"):
            self.error(get("blob", path), 400, "invalid_input")
        self.error(get("blob", "missing"), 404, "path_not_found")
        self.error(get("tree", "notes.txt"), 404, "path_not_found")

    def test_oversized_lists_fail_closed(self):
        for i in range(LIST_LIMIT):
            (self.work / f"file-{i}").touch()
        self.push()
        self.error(
            self.member.get(self.url + "/tree", {"ref": "fix/http", "path": ""}),
            413,
            "limit_exceeded",
        )
        self.error(self.post(self.owner, self.pulls, **self.request), 413, "limit_exceeded")
        self.assertFalse(Pull.objects.exists())

    def test_meta_only_and_file_directory_swap(self):
        git(self.work, "switch", "main")
        self.file.chmod(0o755)
        git(self.work, "switch", "-c", "new")
        self.tips["head_oid"] = self.push()
        self.request["head"] = "new"
        self.create()
        text = self.patch().json()["text"]
        self.assertIn("new mode 100755", text)
        self.assertNotIn("@@", text)
        self.file.rename(self.work / "moved")
        self.file.mkdir()
        (self.file / "child").write_text("descendant")
        self.tips["head_oid"] = self.push()
        self.assertCountEqual(
            self.owner.get(self.detail + "/files").json()["files"],
            ["notes.txt", "notes.txt/child", "moved"],
        )
        text = self.patch().json()["text"]
        self.assertIn("deleted file mode", text)
        self.assertNotIn("descendant", text)

    def test_branch_limit_and_exact_preview_size(self):
        self.file.write_bytes(b"a" * PREVIEW_LIMIT)
        self.push()
        blob = self.member.get(self.url + "/blob", {"ref": "fix/http", "path": "notes.txt"}).json()
        self.assertEqual(blob["kind"], "text")
        self.assertEqual(len(blob["text"]), PREVIEW_LIMIT)
        refs = self.bare / "refs/heads"
        for n in range(LIST_LIMIT):
            (refs / f"extra-{n}").write_text(self.base + "\n")
        self.error(self.member.get(self.url + "/branches"), 413, "limit_exceeded")
