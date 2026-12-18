import io
import tempfile
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .. import export
from ..actions import source_snapshot
from ..errors import Limit, Unavailable
from ..git import GitTimeout, git, repository_path
from .base import git as client


class SourceSnapshotTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA=self.root))
        self.repo = SimpleNamespace(pk=1)
        self.source = repository_path(self.repo)
        client(self.root, "init", "--bare", "--template=", "-b", "main", self.source)
        self.deadline = time.monotonic() + 15

    def write(self, *args, body=b""):
        return (
            git(
                "-c",
                "user.name=Example",
                "-c",
                "user.email=test@example.org",
                *args,
                repo=self.repo,
                body=body,
            )
            .strip()
            .decode()
        )

    def blob(self, data):
        return self.write("hash-object", "-w", "--stdin", body=data)

    def tree(self, *entries):
        return self.write(
            "mktree",
            "-z",
            body=b"".join(
                f"{mode} {kind} {oid}\t".encode() + name + b"\0"
                for mode, kind, oid, name in entries
            ),
        )

    def commit(self, tree, *args):
        return self.write("commit-tree", tree, "-m", "source", *args)

    def snapshot(self, oid):
        return source_snapshot.snapshot(self.repo, oid, deadline=self.deadline)

    def objects(self, path):
        return set(
            client(
                path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"
            ).splitlines()
        )

    def test_only_pinned_objects_survive_branch_move_and_shallow_transfer(self):
        hidden = self.blob(b"private history")
        parent = self.commit(self.tree(("100644", "blob", hidden, b"old")))
        data = b"\0\xff\n$Format:%H$\r\n"
        blob = self.blob(data)
        attrs = b"* export-ignore export-subst filter=lfs\n"
        attributes = self.blob(attrs)
        nested = self.tree(("100755", "blob", blob, b".run"))
        tree = self.tree(
            ("040000", "tree", nested, b"src"),
            ("100644", "blob", blob, b"copy"),
            ("100644", "blob", attributes, b".gitattributes"),
        )
        pin = self.commit(tree, "-p", parent)
        self.write("update-ref", "refs/heads/main", pin)
        later = self.commit(self.tree(), "-p", pin)
        self.write("update-ref", "refs/heads/main", later)
        other = self.commit(self.tree(("100644", "blob", self.blob(b"other"), b"other")))
        self.write("update-ref", "refs/git-platform/private", other)
        self.write("update-ref", "refs/replace/" + pin, other)
        self.write("repack", "-ad")
        expected = {pin, tree, nested, attributes, blob}
        self.assertTrue({parent, hidden, other, later} <= self.objects(self.source))
        with self.snapshot(pin) as path:
            self.assertTrue(path.is_absolute())
            self.assertEqual(client(path, "rev-parse", "--is-bare-repository"), "true")
            self.assertEqual(client(path, "symbolic-ref", "HEAD"), "refs/heads/snapshot")
            self.assertEqual(client(path, "show-ref"), f"{pin} refs/heads/snapshot")
            self.assertEqual(self.objects(path), expected)
            self.assertFalse((path / "objects/info/alternates").exists())
            self.assertFalse((path / "hooks").exists())
            self.assertEqual(client(path, "rev-list", "HEAD"), pin)
            clone = self.root / "clone"
            client(self.root, "clone", "--no-checkout", "--depth=1", path.as_uri(), clone)
            self.assertEqual(client(clone, "rev-parse", "HEAD"), pin)
            self.assertEqual(client(clone, "rev-parse", "--is-shallow-repository"), "true")
            self.assertEqual(self.objects(clone), expected)
            client(clone, "fetch", "origin", parent, success=False)
            fetched = self.root / "fetched"
            client(self.root, "init", "--bare", fetched)
            client(fetched, "fetch", "--depth=1", path.as_uri(), pin)
            self.assertEqual(client(fetched, "rev-parse", "FETCH_HEAD"), pin)
            self.assertEqual(self.objects(fetched), expected)
            self.source.rename(self.root / "offline.git")
            result = source_snapshot.archive(path, deadline=self.deadline)
            self.assertEqual(result, source_snapshot.archive(path, deadline=self.deadline))
            with zipfile.ZipFile(io.BytesIO(result)) as archive:
                self.assertEqual(archive.namelist(), [".gitattributes", "copy", "src/.run"])
                self.assertEqual(archive.read(".gitattributes"), attrs)
                for name, mode in (("src/.run", 0o100755), ("copy", 0o100644)):
                    self.assertEqual(archive.read(name), data)
                    self.assertEqual(archive.getinfo(name).external_attr >> 16, mode)
        self.assertFalse(path.exists())

    def test_opaque_gitlink_and_symlink_and_unsafe_names_never_enter_zip(self):
        blob = self.blob(b"../outside")
        target = self.commit(self.tree())
        for mode, kind, oid, name in (
            ("160000", "commit", target, b"submodule"),
            ("120000", "blob", blob, b"link"),
            *(
                ("100644", "blob", blob, name)
                for name in (b"C:private", b"..\\private", b"private\n", b"private\xff")
            ),
        ):
            with self.subTest(name=name):
                tree = self.tree((mode, kind, oid, name))
                pin = self.commit(tree)
                with self.snapshot(pin) as path:
                    expected = {tree, pin} if kind == "commit" else {tree, pin, blob}
                    self.assertEqual(self.objects(path), expected)
                    with self.assertRaises(Unavailable) as caught:
                        source_snapshot.archive(path, deadline=self.deadline)
                    self.assertNotIn("private", str(caught.exception))

    def test_requires_exact_commit_and_cleans_up_on_failure(self):
        tree = self.tree()
        pin = self.commit(tree)
        self.write("update-ref", "refs/heads/main", pin)
        self.write("tag", "-a", "release", "-m", "release", pin)
        tag = self.write("rev-parse", "refs/tags/release")
        for value in (tag, tree, "main", pin.upper(), pin[:12], "f" * 40, pin + "\n"):
            with self.subTest(value=value), self.assertRaises(Unavailable), self.snapshot(value):
                self.fail("Unexpected snapshot")
        self.assertEqual(list(self.root.iterdir()), [self.root / "repos"])
        with self.assertRaisesRegex(RuntimeError, "caller"), self.snapshot(pin) as path:
            with zipfile.ZipFile(
                io.BytesIO(source_snapshot.archive(path, deadline=self.deadline))
            ) as z:
                self.assertEqual(z.namelist(), [])
            raise RuntimeError("caller")
        self.assertFalse(path.exists())

    def test_corrupt_or_absent_blob_never_published(self):
        oid = self.blob(b"pinned")
        replacement = self.blob(b"secret")
        pin = self.commit(self.tree(("100644", "blob", oid, b"file")))
        objects = self.source / "objects"
        file = objects / oid[:2] / oid[2:]
        file.unlink()
        with self.assertRaises(Unavailable), self.snapshot(pin):
            self.fail("Missing blob")
        file.write_bytes((objects / replacement[:2] / replacement[2:]).read_bytes())
        with self.assertRaises(Unavailable), self.snapshot(pin):
            self.fail("Wrong blob")

    def test_does_not_borrow_missing_objects_from_an_alternate(self):
        pin = self.commit(self.tree())
        other = self.root / "other.git"
        self.source.rename(other)
        client(self.root, "init", "--bare", self.source)
        (self.source / "objects/info/alternates").write_text(str(other / "objects") + "\n")
        self.assertEqual(self.write("cat-file", "-t", pin), "commit")
        with self.assertRaises(Unavailable), self.snapshot(pin):
            self.fail("Borrowed source")

    def test_missing_tree_fails_even_if_git_can_synthesize_an_empty_tree(self):
        tree = self.tree()
        pin = self.commit(tree)
        (self.source / "objects" / tree[:2] / tree[2:]).unlink()
        with self.assertRaises(Unavailable), self.snapshot(pin):
            self.fail("Absent tree")
        self.assertEqual(self.tree(), tree)
        self.write("update-ref", "refs/heads/main", pin)
        self.write("repack", "-ad")
        self.assertFalse((self.source / "objects" / tree[:2] / tree[2:]).exists())
        with self.snapshot(pin) as path:
            self.assertEqual(self.objects(path), {pin, tree})

    def test_limits_count_each_path_before_copy(self):
        blob = self.blob(b"data")
        subtree = self.tree(("100644", "blob", blob, b"x"))
        tree = self.tree(*[("040000", "tree", subtree, name) for name in (b"a", b"b")])
        pin = self.commit(tree)
        for module, limit, value in (
            (export, "MAX_FILES", 1),
            (export, "MAX_FILE", 3),
            (export, "MAX_TOTAL", 7),
            (source_snapshot, "MAX_COMMIT", 1),
            (source_snapshot, "MAX_TREES", 2),
            (source_snapshot, "MAX_TREE_BYTES", 60),
        ):
            with (
                self.subTest(limit=limit),
                patch.object(module, limit, value),
                self.assertRaises(Limit),
                self.snapshot(pin),
            ):
                self.fail("Exceeded limit")
        with self.snapshot(pin) as path, patch.object(source_snapshot, "GIT_LIMIT", 100):
            with self.assertRaises(Limit):
                source_snapshot.archive(path, deadline=self.deadline)

    def test_deadline_applies_to_both_operations(self):
        pin = self.commit(self.tree())
        with self.assertRaises(GitTimeout), source_snapshot.snapshot(self.repo, pin, deadline=0):
            self.fail("Expired")
        with self.snapshot(pin) as path:
            with self.assertRaises(GitTimeout):
                source_snapshot.archive(path, deadline=0)
