"""Git work for one repository operation. Never call Git inside a SQL transaction."""

import fcntl
import hashlib
import os
import stat
import time
from contextlib import contextmanager

from django.conf import settings

from .browse import is_safe_branch
from .errors import Unavailable, invalid
from .git import READ_TIMEOUT, GitFailure, git, repository_path
from .git import oid as oid
from .proposal_store import current, inspect_ref

LOCK_TIMEOUT = 3
# Git defaults to a smaller inexact rename search in diff-tree than in merge-tree.
RENAME_LIMIT = 7000
OID = r"[0-9a-f]{40}"


class Busy(Unavailable):
    def __init__(self):
        super().__init__("Repository lock")


@contextmanager
def locked(repo, *, deadline=None):
    from .models import Space

    root = settings.DATA / ("spaces" if isinstance(repo, Space) else "repos")
    if root.is_symlink():
        raise Unavailable("Repository lock")
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / f".writer-{repo.pk}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    # Explicit LOCK_UN would release the shared lock of a surviving Git child.
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise Unavailable("Repository lock")
        until = time.monotonic() + LOCK_TIMEOUT
        if deadline is not None:
            until = min(until, deadline)
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise Busy() from None
                time.sleep(min(remaining, 0.05))
                if time.monotonic() >= until:
                    raise Busy() from None
        yield Publication(repo, fd)


def parents(attempt):
    return [attempt.base_oid, attempt.head_oid] if attempt.method == "merge" else [attempt.base_oid]


def evidence_refs(attempt):
    prefix = f"refs/git-platform/merges/{attempt.pk}"
    return f"{prefix}/result", f"{prefix}/source"


class InvalidEvidence(Unavailable):
    pass


class Conflict(Exception):
    pass


class Publication:
    def __init__(self, repo, fd):
        self.repo = repo
        self.fd = fd
        self.deadline = time.monotonic() + READ_TIMEOUT

    def run(self, *args, **options):
        return git(*args, repo=self.repo, deadline=self.deadline, pass_fds=(self.fd,), **options)

    def validate_branch(self, name):
        if not is_safe_branch(name) and (
            not name
            or len(name.encode()) > 255
            or self.run("check-ref-format", f"refs/heads/{name}", missing_ok=True) is None
        ):
            raise invalid("Expected a branch name of at most 255 UTF-8 bytes.")

    def refs_map(self, *names):
        if not names:
            return {}
        # for-each-ref treats *, ?, [ as pattern wildcards; fall back to exact show-ref for those.
        if any(any(ch in name for ch in "*?[") for name in names):
            return {name: val for name in names if (val := self._single_ref(name)) is not None}
        output = self.run("for-each-ref", "--format=%(refname)%00%(objectname)", "--", *names)
        wanted = set(names)
        found = {}
        for row in output.splitlines():
            if row:
                refname, _, value = row.partition(b"\0")
                decoded = refname.decode("utf-8", errors="surrogateescape")
                if decoded in wanted:
                    found[decoded] = oid(value + b"\n")
        # A broken loose ref can disappear from for-each-ref with only a warning.
        for name in wanted - found.keys():
            if (value := self._single_ref(name)) is not None:
                found[name] = value
        return found

    def _single_ref(self, name):
        try:
            self.run("show-ref", "--exists", name)
        except GitFailure as error:
            if error.returncode == 2:
                return None
            raise
        return oid(self.run("show-ref", "--verify", "--hash", "--", name))

    def ref(self, name):
        return self._single_ref(name)

    def comparison(self, pull):
        base_ref = "refs/heads/" + pull.base
        pin = current(pull)
        head_ref = pin.ref if pin else "refs/heads/" + pull.head
        if pin:
            base, head = self.ref(base_ref), inspect_ref(self, head_ref)
        else:
            found = self.refs_map(base_ref, head_ref)
            base, head = found.get(base_ref), found.get(head_ref)
        if not base or not head or (pin and head != pin.head_oid):
            return None
        common = self.run("merge-base", base, head, missing_ok=True)
        if common is None:
            return None
        return {"base_oid": base, "head_oid": head, "merge_base_oid": oid(common)}

    def tree(self, commit):
        return oid(self.run("rev-parse", "--verify", commit + "^{tree}"))

    def empty(self, revision):
        raw = self.run(
            "cat-file",
            "--batch-check=%(objecttype) %(objectname)",
            body=(
                f"{revision['head_oid']}^{{tree}}\n{revision['merge_base_oid']}^{{tree}}\n"
            ).encode(),
        )
        lines = raw.splitlines()
        if len(lines) != 2:
            raise Unavailable("Git object ID")
        trees = []
        for line in lines:
            kind, _, value = line.partition(b" ")
            if kind != b"tree":
                raise Unavailable("Git object ID")
            trees.append(oid(value + b"\n"))
        return trees[0] == trees[1]

    def changes(self, ancestor, tree):
        # Keep byte paths and full modes and IDs. An apparent deletion and
        # addition may represent one renamed file edited on the other branch.
        data = self.run(
            "diff-tree",
            "-r",
            "--raw",
            "--no-abbrev",
            "-z",
            "--find-renames",
            f"-l{RENAME_LIMIT}",
            "--no-ext-diff",
            "--no-textconv",
            ancestor,
            tree,
            "--",
        )
        parts = iter(data.split(b"\0")[:-1])
        paths, renames = {}, {}
        for header in parts:
            old_mode, mode, old_oid, blob, status = header[1:].split()
            path = next(parts)
            if status.startswith(b"R"):
                destination = next(parts)
                renames[path] = (destination, (old_mode, old_oid))
                paths[path] = None
                path = destination
            paths[path] = None if status == b"D" else (mode, blob)
        return paths, renames

    def check_renames(self, renames, side, other, merged):
        for old, (new, original) in renames.items():
            if other.get(old) is None or new in other:
                continue
            if old not in merged or merged[old] is not None or not merged.get(new):
                raise Unavailable("Unexpected rename paths")
            # Check each field separately. A chmod can accompany a pure
            # rename while a content edit arrives from the opposite side.
            for prior, moved, edited, result in zip(
                original, side[new], other[old], merged[new], strict=True
            ):
                if moved == prior or edited == prior or moved == edited:
                    if result != (edited if moved == prior else moved):
                        raise Unavailable("Unexpected rename content")
            other[new] = other.pop(old)

    def prepare(self, attempt, revision):
        base, head, common = attempt.base_oid, attempt.head_oid, revision["merge_base_oid"]
        if self.run("merge-base", "--all", base, head) != f"{common}\n".encode():
            raise Unavailable("Unique merge base")
        try:
            tree = oid(
                self.run(
                    "-c",
                    f"merge.renameLimit={RENAME_LIMIT}",
                    "merge-tree",
                    "--write-tree",
                    base,
                    head,
                )
            )
        except GitFailure as error:
            if error.returncode == 1:
                raise Conflict from None
            raise
        if tree == self.tree(base):
            raise Unavailable("Empty result")
        left, left_moves = self.changes(common, base)
        right, right_moves = self.changes(common, head)
        merged, _ = self.changes(common, tree)
        self.check_renames(left_moves, left, right, merged)
        self.check_renames(right_moves, right, left, merged)
        if merged.keys() - left.keys() - right.keys():
            raise Unavailable("Unexpected merge paths")
        for path in left.keys() | right.keys():
            if path not in left or path not in right or left[path] == right[path]:
                if path not in merged or merged[path] != left.get(path, right.get(path)):
                    raise Unavailable("Unexpected merge content")
        identity = {
            "GIT_" + role + "_" + field: value
            for role in ("AUTHOR", "COMMITTER")
            for field, value in (("NAME", "Git Platform"), ("EMAIL", "merge@localhost"))
        }
        args = [arg for parent in parents(attempt) for arg in ("-p", parent)]
        message = (
            f"Land pull request #{attempt.pull.number} ({attempt.method}, attempt {attempt.pk})"
        )
        attempt.tree_oid = tree
        attempt.candidate_oid = oid(
            self.run("commit-tree", tree, *args, "-m", message, env=identity)
        )
        self.verify_commit(attempt)

    def verify_commit(self, attempt):
        data = self.run("cat-file", "commit", attempt.candidate_oid)
        headers = data.partition(b"\n\n")[0].split(b"\n")
        expected = [f"tree {attempt.tree_oid}", *[f"parent {p}" for p in parents(attempt)]]
        structural = [h for h in headers if h.startswith((b"tree ", b"parent "))]
        actual = hashlib.sha1(f"commit {len(data)}\0".encode() + data).hexdigest()
        if actual != attempt.candidate_oid or structural != [h.encode() for h in expected]:
            raise InvalidEvidence("Commit verification")
        checks = (
            (attempt.tree_oid, b"tree"),
            (attempt.base_oid, b"commit"),
            (attempt.head_oid, b"commit"),
        )
        types = self.run(
            "cat-file",
            "--batch-check=%(objecttype)",
            body="".join(f"{obj}\n" for obj, _ in checks).encode(),
        ).splitlines()
        if len(types) != len(checks) or any(
            actual != expected_kind
            for actual, (_, expected_kind) in zip(types, checks, strict=True)
        ):
            raise InvalidEvidence("Missing merge object")

    def publish(self, attempt):
        result, source = evidence_refs(attempt)
        commands = [
            "start",
            f"verify {attempt.source_ref}",
            attempt.head_oid,
            f"update {attempt.target_ref}",
            attempt.candidate_oid,
            attempt.base_oid,
            f"create {result}",
            attempt.candidate_oid,
            f"create {source}",
            attempt.head_oid,
            "prepare",
            "commit",
            "",
        ]
        self.run("update-ref", "--no-deref", "--stdin", "-z", body="\0".join(commands).encode())

    def outcome(self, attempt):
        result, source = evidence_refs(attempt)
        root = repository_path(self.repo)
        for name in ("HEAD", "packed-refs", attempt.source_ref, attempt.target_ref, result, source):
            try:
                (root / (name + ".lock")).lstat()
            except FileNotFoundError:
                continue
            return "recovery_required"
        if attempt.pull.external and inspect_ref(self, attempt.source_ref) != attempt.head_oid:
            return "recovery_required"
        target = self.ref(attempt.target_ref)
        refs = (self.ref(result), self.ref(source))
        self.verify_commit(attempt)
        if target == attempt.candidate_oid and refs == (attempt.candidate_oid, attempt.head_oid):
            return "merged"
        if target == attempt.base_oid and refs == (None, None):
            return "failed"
        return "recovery_required"

    def evidence(self, attempt):
        if not attempt or attempt.status != "merged":
            return None
        proof = {
            "oid": attempt.candidate_oid,
            "tree": attempt.tree_oid,
            "parents": parents(attempt),
            "verified": False,
            "reachable": None,
        }
        result, source = evidence_refs(attempt)
        try:
            found = self.refs_map(result, source)
            if found.get(result) != attempt.candidate_oid or found.get(source) != attempt.head_oid:
                return proof
            self.verify_commit(attempt)
            proof["verified"] = True
            # Current reachability is independent of the recorded merge proof.
            target = self.ref(attempt.target_ref)
            if target:
                proof["reachable"] = (
                    self.run(
                        "merge-base",
                        "--is-ancestor",
                        attempt.candidate_oid,
                        target,
                        missing_ok=True,
                    )
                    is not None
                )
        except (GitFailure, InvalidEvidence):
            # Missing/corrupt evidence must not erase the historical proof.
            pass
        return proof
