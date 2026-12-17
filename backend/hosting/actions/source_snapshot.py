"""Disposable, single-commit Git stores for already authorized source reads."""

import hashlib
import io
import re
import tempfile
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

from .. import export
from ..errors import GIT_LIMIT, Limit, Unavailable
from ..git import GitTimeout, git, repository_path
from ..spaces.storage import run

MAX_COMMIT = 1024**2
MAX_TREES = 4096
MAX_TREE_BYTES = 8 * 1024**2
REF = "refs/heads/snapshot"
EMPTY_TREE = b"4b825dc642cb6eb9a060e54bf8d69288fbee4904"


def _check_time(deadline):
    if time.monotonic() >= deadline:
        raise GitTimeout()


def _sizes(read, ids, kind, maximum, remaining):
    body = b"".join(oid + b"\n" for oid in ids)
    lines = read("cat-file", "--batch-check", body=body, limit=len(ids) * 80).splitlines()
    if len(lines) != len(ids):
        raise Unavailable("Source objects")
    sizes = []
    for oid, line in zip(ids, lines, strict=True):
        prefix = oid + b" " + kind + b" "
        if not line.startswith(prefix) or not line[len(prefix) :].isdigit():
            raise Unavailable("Source objects")
        size = int(line[len(prefix) :])
        remaining -= size
        if size > maximum or remaining < 0:
            raise Limit()
        sizes.append(size)
    return sizes


def _contents(read, ids, kind, sizes, deadline):
    body = b"".join(oid + b"\n" for oid in ids)
    data = read("cat-file", "--batch", body=body, limit=sum(sizes) + len(ids) * 64)
    offset = 0
    for oid, size in zip(ids, sizes, strict=True):
        _check_time(deadline)
        description = kind + b" " + str(size).encode()
        header = oid + b" " + description + b"\n"
        if not data.startswith(header, offset):
            raise Unavailable("Source objects")
        start = offset + len(header)
        content = data[start : start + size]
        offset = start + size + 1
        digest = hashlib.sha1(description + b"\0")
        digest.update(content)
        if data[offset - 1 : offset] != b"\n" or digest.hexdigest().encode() != oid:
            raise Unavailable("Source objects")
        yield content
    if offset != len(data):
        raise Unavailable("Source objects")


def _closure(read, commit, deadline):
    sizes = _sizes(read, [commit], b"commit", MAX_COMMIT, MAX_COMMIT)
    (raw,) = _contents(read, [commit], b"commit", sizes, deadline)
    root = re.match(rb"tree ([a-f0-9]{40})\n", raw)
    if not root:
        raise Unavailable("Source commit")

    # Charge repeated subtrees and blobs once per path, even though the pack
    # needs only one copy. Never ask Git to traverse a parent or a gitlink.
    objects = {commit}
    trees = [root[1]]
    count = 1
    remaining = MAX_TREE_BYTES
    files = 0
    blobs = []
    while trees:
        sizes = _sizes(read, trees, b"tree", MAX_TREE_BYTES, remaining)
        remaining -= sum(sizes)
        objects.update(trees)
        children = []
        for tree in _contents(read, trees, b"tree", sizes, deadline):
            offset = 0
            while offset < len(tree):
                end = tree.find(b"\0", offset)
                if end < 0 or end + 21 > len(tree):
                    raise Unavailable("Source tree")
                mode = tree[offset:end].partition(b" ")[0]
                oid = tree[end + 1 : end + 21].hex().encode()
                offset = end + 21
                if mode == b"40000":
                    count += 1
                    if count > MAX_TREES:
                        raise Limit()
                    children.append(oid)
                else:
                    files += 1
                    if files > export.MAX_FILES:
                        raise Limit()
                    if mode in (b"100644", b"100755", b"120000"):
                        blobs.append(oid)
                    elif mode != b"160000":
                        raise Unavailable("Source tree")
        trees = children
    if blobs:
        _sizes(read, blobs, b"blob", export.MAX_FILE, export.MAX_TOTAL)
    return objects.union(blobs)


def _materialize(path, repo, commit, deadline):
    source = repository_path(repo) / "objects"
    if source.is_symlink() or (source / "info/alternates").exists():
        raise Unavailable("Source storage")
    git(
        "init",
        "--bare",
        "--template=",
        "--initial-branch=snapshot",
        "--object-format=sha1",
        str(path),
        deadline=deadline,
    )

    def read(*args, **kwargs):
        # Use the empty store's config and refs even while reading source objects.
        return run(
            path, *args, env={"GIT_OBJECT_DIRECTORY": str(source)}, deadline=deadline, **kwargs
        )

    expected = _closure(read, commit.encode(), deadline)
    # Git synthesizes the empty tree even for cat-file -e. If it isn't loose,
    # --incremental must omit it as already packed, leaving no pack to emit.
    empty = EMPTY_TREE.decode()
    if EMPTY_TREE in expected and not (source / empty[:2] / empty[2:]).is_file():
        if read(
            "pack-objects", "--stdout", "--incremental", "--non-empty", body=EMPTY_TREE + b"\n"
        ):
            raise Unavailable("Source tree")
    pack = read(
        "pack-objects",
        "--stdout",
        "--no-reuse-object",
        "--no-reuse-delta",
        "--window=0",
        body=b"".join(oid + b"\n" for oid in expected),
    )
    run(path, "index-pack", "--stdin", body=pack, deadline=deadline)
    (path / "shallow").write_text(commit + "\n", encoding="ascii")
    run(path, "update-ref", REF, commit, deadline=deadline)
    # index-pack computes IDs from the received bytes, independently of source names.
    actual = run(
        path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)", deadline=deadline
    )
    if set(actual.splitlines()) != expected:
        raise Unavailable("Source verification")
    run(path, "fsck", "--strict", deadline=deadline)
    _check_time(deadline)


@contextmanager
def snapshot(repo, commit, *, deadline):
    """The caller authorizes the pin and holds the publication lock during entry."""
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise Unavailable("Source commit")
    _check_time(deadline)
    try:
        temporary = tempfile.TemporaryDirectory(dir=settings.DATA)
    except OSError:
        raise Unavailable("Source storage") from None
    try:
        path = Path(temporary.name)
        try:
            _materialize(path, repo, commit, deadline)
        except OSError:
            raise Unavailable("Source storage") from None
        yield path
    finally:
        try:
            temporary.cleanup()
        except OSError:
            raise Unavailable("Source cleanup") from None


def archive(path, *, deadline):
    """Return a deterministic regular-file ZIP from a live snapshot."""

    def read(*args, **kwargs):
        return run(path, *args, deadline=deadline, **kwargs)

    try:
        files = export.manifest(
            read("ls-tree", "-rtzl", "--full-tree", REF, "--", limit=20 * 1024**2)
        )
    except ValueError:
        raise Unavailable("Source archive") from None
    ids = [oid for _, _, oid, _ in files]
    sizes = [size for _, _, _, size in files]
    # Stored ZIP entries have a local and a central header, each with the name.
    length = 22
    for name, _, _, size in files:
        encoded = name.encode()
        if ":" in name or any(part.endswith((" ", ".")) for part in name.split("/")):
            raise Unavailable("Source archive")
        length += 76 + 2 * len(encoded) + size
        if len(encoded) > 65535 or length > GIT_LIMIT:
            raise Limit()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as output:
        contents = _contents(read, ids, b"blob", sizes, deadline)
        for (name, mode, _, _), content in zip(files, contents, strict=True):
            entry = zipfile.ZipInfo(name)
            entry.external_attr = int(mode, 8) << 16
            output.writestr(entry, content)
    _check_time(deadline)
    return buffer.getvalue()
