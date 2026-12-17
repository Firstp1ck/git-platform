import hashlib
import os
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from ..actions import source_lfs, source_snapshot
from ..errors import Problem, Unavailable
from ..git import GitTimeout, git, repository_path
from .base import git as client

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
POINTER = (
    b"version https://git-lfs.github.com/spec/v1\n"
    b"oid sha256:ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad\n"
    b"size 3\n"
)


class SourceLFSTests(SimpleTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(DATA=self.root))
        self.repo = SimpleNamespace(pk=1)
        self.source = repository_path(self.repo)
        client(self.root, "init", "--bare", "--template=", "-b", "main", self.source)
        self.file = self.source / "lfs/objects/ba/78" / ABC
        self.deadline = time.monotonic() + 15

    def write(self, *args, body=b""):
        return (
            git(
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.org",
                *args,
                repo=self.repo,
                body=body,
            )
            .strip()
            .decode()
        )

    def tree(self, *entries):
        body = b""
        for mode, name, data in entries:
            if mode in ("100644", "100755", "120000"):
                kind = "blob"
                oid = self.write("hash-object", "-w", "--stdin", body=data)
            else:
                kind = "tree" if mode == "040000" else "commit"
                oid = data
            body += f"{mode} {kind} {oid}\t{name}\0".encode()
        return self.write("mktree", "-z", body=body)

    def snapshot(self, tree, *args):
        pin = self.write("commit-tree", tree, "-m", "pin", *args)
        return source_snapshot.snapshot(self.repo, pin, deadline=self.deadline)

    def test_only_current_regular_files_and_executables_count(self):
        hidden = POINTER.replace(ABC.encode(), b"f" * 64)
        parent = self.write("commit-tree", self.tree(("100644", "old", hidden)), "-m", "old")
        nested = self.tree(("100755", "run\nme", POINTER))
        empty = POINTER.replace(ABC.encode(), EMPTY.encode()).replace(b"size 3", b"size 0")
        tree = self.tree(
            ("040000", "src", nested),
            ("100644", "one", empty),
            ("100644", "two", empty),
            ("120000", "link", POINTER.replace(ABC.encode(), b"a" * 64)),
            ("160000", "dep", parent),
            ("100644", ".lfsconfig", b"[lfs]\nurl = file:///outside\n"),
        )
        with self.snapshot(tree, "-p", parent) as path:
            self.assertEqual(source_lfs.pointers(path, deadline=self.deadline), {ABC: 3, EMPTY: 0})
        self.assertFalse(path.exists())

    def test_noncanonical_and_oversized_pointers_do_not_count(self):
        invalid = [
            POINTER.rstrip(),
            POINTER + b"\n",
            POINTER.replace(b"\n", b"\r\n"),
            POINTER.replace(b"size 3", b"size 03"),
            POINTER.replace(b"size 3", b"size +3"),
            POINTER.replace(b"size 3", b"size 33554433"),
            POINTER.replace(b"oid ", b"ext-0-test sha256:abc\noid "),
            POINTER.replace(ABC.encode(), ABC.upper().encode()),
            POINTER.replace(b"v1", b"v2"),
            POINTER + bytes(1024 - len(POINTER)),
        ]
        tree = self.tree(*[("100644", str(i), data) for i, data in enumerate(invalid)])
        for value in (tree, self.tree()):
            with self.snapshot(value) as path:
                self.assertEqual(source_lfs.pointers(path, deadline=self.deadline), {})
        maximum = POINTER.replace(b"size 3", b"size 33554432")
        with self.snapshot(self.tree(("100644", "maximum", maximum))) as path:
            self.assertEqual(source_lfs.pointers(path, deadline=self.deadline), {ABC: 33554432})
        with self.snapshot(self.tree(("100644", "a", maximum), ("100644", "b", POINTER))) as path:
            with self.assertRaises(Unavailable):
                source_lfs.pointers(path, deadline=self.deadline)

    def read(self):
        return source_lfs.read_object(self.repo, {ABC: 3}, ABC, deadline=self.deadline)

    def denied(self):
        with self.assertRaises(Problem) as caught:
            self.read()
        self.assertNotIn(ABC, str(caught.exception))
        self.assertNotIn(str(self.root), str(caught.exception))

    def test_local_bytes_must_match_both_size_and_digest(self):
        self.denied()
        other = repository_path(SimpleNamespace(pk=2)) / self.file.relative_to(self.source)
        other.parent.mkdir(parents=True)
        other.write_bytes(b"abc")
        self.denied()
        self.file.parent.mkdir(parents=True)
        for data in (b"", b"ab", b"abcd", b"xyz"):
            self.file.write_bytes(data)
            self.denied()
        self.file.write_bytes(b"abc")
        self.assertEqual(self.read(), b"abc")
        for oid, size in (
            (ABC, None),
            (ABC, True),
            (ABC, -1),
            (ABC, 33554433),
            (ABC.upper(), 3),
            ("../x", 3),
        ):
            with self.subTest(oid=oid, size=size), self.assertRaises(Problem):
                source_lfs.read_object(
                    self.repo, {} if size is None else {oid: size}, oid, deadline=self.deadline
                )
        empty = self.source / "lfs/objects/e3/b0" / EMPTY
        empty.parent.mkdir(parents=True)
        empty.touch()
        self.assertEqual(
            source_lfs.read_object(self.repo, {EMPTY: 0}, EMPTY, deadline=self.deadline), b""
        )

    def test_links_and_special_files_fail_closed_and_descriptors_close(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"abc")
        for part in (self.file, *self.file.parents):
            if part == self.root:
                break
            with self.subTest(part=part):
                moved = part.rename(self.root / "foreign")
                part.symlink_to(moved)
                self.denied()
                part.unlink()
                moved.rename(part)
        (self.root / "other").hardlink_to(self.file)
        self.denied()
        self.file.unlink()
        os.mkfifo(self.file)
        self.denied()
        self.file.unlink()
        self.file.mkdir()
        self.denied()
        self.assertFalse(
            any(fd.resolve().is_relative_to(self.root) for fd in Path("/proc/self/fd").iterdir())
        )

    def test_directory_replaced_during_hashing(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"abc")
        digest = hashlib.sha256

        def replace(data):
            self.file.parent.rename(self.root / "removed")
            self.file.parent.mkdir()
            self.file.write_bytes(b"abc")
            return digest(data)

        with patch.object(hashlib, "sha256", replace):
            self.denied()

    def test_shared_deadline(self):
        with self.snapshot(self.tree()) as path, self.assertRaises(GitTimeout):
            source_lfs.pointers(path, deadline=0)
        self.deadline = 0
        with self.assertRaises(GitTimeout):
            self.read()

    def test_deadline_expires_during_digest(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"abc")
        digest = hashlib.sha256
        with patch.object(time, "monotonic", return_value=self.deadline - 1) as clock:

            def expire(data):
                clock.return_value = self.deadline
                return digest(data)

            with patch.object(hashlib, "sha256", expire), self.assertRaises(GitTimeout):
                self.read()
