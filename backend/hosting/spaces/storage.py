"""Only application-selected paths may identify a Git destination."""

import hashlib
import os
import re
import secrets
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from django.conf import settings

from ..browse import decode
from ..errors import GIT_LIMIT, Unavailable
from ..git import HTTP_TIMEOUT, budget, git, repository_path
from ..layout import sync


def opaque():
    return secrets.token_hex(16)


def sync_tree(root):
    for path, _dirs, files in root.walk(top_down=False):
        for name in files:
            sync(path / name)
        sync(path)
    sync(root.parent)


def rename(source, target):
    if os.path.lexists(target) or source.is_symlink() or target.parent.is_symlink():
        raise Unavailable("Store reservation")
    source.rename(target)
    sync(source.parent)
    sync(target.parent)


def verify_empty(template, existing):
    """Only reuse an exact empty Git store left by a rolled-back creation."""
    if existing.is_symlink() or not existing.is_dir():
        raise Unavailable("Repository storage")
    remaining = {item.name: item for item in template.iterdir()}
    for item in existing.iterdir():
        expected = remaining.pop(item.name, None)
        if expected is None or item.is_symlink():
            raise Unavailable("Unexpected repository content")
        if expected.is_dir():
            verify_empty(expected, item)
        elif (
            not item.is_file()
            or item.stat().st_nlink != 1
            or item.stat().st_size != expected.stat().st_size
            or item.read_bytes() != expected.read_bytes()
        ):
            raise Unavailable("Unexpected repository content")
    if remaining:
        raise Unavailable("Incomplete repository storage")


def empty(path, branch="main"):
    git(
        "init",
        "--bare",
        "--template=",
        "--initial-branch=" + branch,
        "--object-format=sha1",
        str(path),
    )


@contextmanager
def stage(*fds, branch="main", deadline=None):
    staging = settings.DATA / "staging"
    if staging.is_symlink():
        raise Unavailable("Staging")
    staging.mkdir(mode=0o700, exist_ok=True)
    with (
        budget(deadline if deadline is not None else time.monotonic() + HTTP_TIMEOUT, fds),
        tempfile.TemporaryDirectory(dir=staging) as tmp,
    ):
        path = Path(tmp) / "store.git"
        empty(path, branch)
        yield path


def run(path, *args, env=None, **kwargs):
    return git(
        *args,
        env={
            "GIT_DIR": str(path),
            "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1",
            **(env or {}),
        },
        **kwargs,
    )


def refs(path):
    output = run(path, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)")
    result = {}
    for line in output.split(b"\n"):
        if line:
            ref, value, sym = line.split(b"\0")
            if sym or not re.fullmatch(rb"[a-f0-9]{40}", value):
                raise Unavailable("Ref verification")
            result[decode(ref)] = value.decode("ascii")
    return result


def tip(path, branch):
    return refs(path).get("refs/heads/" + branch)


def pack(path, tips, exclude=()):
    revisions = [*tips, *("^" + item for item in exclude)]
    return run(
        path,
        "pack-objects",
        "--no-reuse-delta",
        "--no-reuse-object",
        "--stdout",
        "--revs",
        body=("\n".join(revisions) + "\n").encode(),
        timeout=HTTP_TIMEOUT,
    )


def unpack(path, body):
    run(
        path,
        "-c",
        "core.fsync=committed",
        "index-pack",
        "--strict",
        "--stdin",
        f"--max-input-size={GIT_LIMIT}",
        body=body,
        timeout=HTTP_TIMEOUT,
    )


def stage_refs(source, path, selected=None):
    # Only a disposable scratch repository can borrow its own destination's
    # objects. The reverse link would expose unadmitted input to readers.
    if path.parent.parent != settings.DATA / "staging":
        raise Unavailable("Expected a temporary Git store")
    objects = path / "objects"
    relative = os.path.relpath(source / "objects", objects)
    (objects / "info/alternates").write_text(relative + "\n", encoding="ascii")
    selected = (
        selected
        if selected is not None
        else {
            key: value
            for key, value in refs(source).items()
            if key.startswith(("refs/heads/", "refs/tags/"))
        }
    )
    return install_refs(path, selected)


def seed(source, path, selected):
    # A new space keeps an independent copy of the selected public ancestry.
    unpack(path, pack(source, selected.values()))
    return install_refs(path, selected)


def install_refs(path, selected):
    if selected:
        run(
            path,
            "update-ref",
            "--stdin",
            body="".join(f"create {key} {value}\n" for key, value in selected.items()).encode(),
        )
    if refs(path) != selected:
        raise Unavailable("Staging verification")
    return selected


def install(path, branch, old, new, body, digest):
    if not body or hashlib.sha256(body).hexdigest() != digest:
        raise Unavailable("Journal evidence")
    before = tip(path, branch)
    if before not in (old, new):
        raise Unavailable("Conflicting branch")
    # A previous writer may have installed the ref before losing object data.
    unpack(path, body)
    if before == old:
        run(
            path,
            "-c",
            "core.fsync=committed",
            "update-ref",
            "--no-deref",
            "refs/heads/" + branch,
            new,
            old or "0" * 40,
        )
    if tip(path, branch) != new or run(path, "cat-file", "-t", new) != b"commit\n":
        raise Unavailable("Ref installation")


def provision(space, fd):
    path = repository_path(space)
    if space.provisioned:
        if not path.is_dir():
            raise Unavailable("Missing private store")
        return
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if not path.exists():
        with stage(fd) as directory:
            sync_tree(directory)
            rename(directory, path)
    if refs(path) or run(path, "cat-file", "--batch-all-objects", "--batch-check"):
        raise Unavailable("Unexpected private store")
    space.provisioned = True
    space.save(update_fields=["provisioned"])
