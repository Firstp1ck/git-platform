"""Isolate selected histories and publish a single expected-ID ref transaction."""

import os
import re

from ..errors import LIST_LIMIT, Limit
from ..git import GitFailure, repository_path
from ..spaces import storage
from ..spaces.storage import run
from . import refs
from .refs import Stop
from .transport import LISTING


def check_loose(path, tips):
    # for-each-ref quietly skips broken loose refs, including dangling symrefs.
    # Treat them as unreadable rather than inferring a source deletion.
    for name in (
        "HEAD.lock",
        "packed-refs.lock",
        "shallow",
        "objects/info/alternates",
        "info/grafts",
    ):
        if os.path.lexists(path / name):
            raise Stop("uncertain")
    if (path / "refs").is_symlink():
        raise Stop("uncertain")
    count = 0
    for namespace in (refs.HEADS, refs.TAGS):
        root = path / namespace
        if not os.path.lexists(root):
            continue
        stack = [root]
        while stack:
            directory = stack.pop()
            if directory.is_symlink():
                raise Stop("uncertain")
            with os.scandir(directory) as entries:
                for entry in entries:
                    count += 1
                    if count > LISTING:
                        raise Limit()
                    name = directory / entry.name
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(name)
                    elif (
                        not entry.is_file(follow_symlinks=False)
                        or str(name.relative_to(path)) not in tips
                    ):
                        raise Stop("uncertain")


def snapshot(repo):
    path = repository_path(repo)
    raw = run(
        path,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)%00%(symref)",
        "refs/heads/",
        "refs/tags/",
        limit=LISTING,
    )
    tips = {}
    for row in raw.splitlines():
        name, oid, sym = row.decode().split("\0")
        refs.validate(name)
        if sym or not re.fullmatch("[0-9a-f]{40}", oid):
            raise Stop("remote_error")
        tips[name] = oid
        if len(tips) > LIST_LIMIT:
            raise Limit()
    check_loose(path, tips)
    types(path, tips)
    default = run(path, "symbolic-ref", "-q", "HEAD", missing_ok=True, limit=LISTING)
    return tips, default.decode().removesuffix("\n") if default else None


def types(path, tips):
    if not tips:
        return
    values = run(
        path,
        "cat-file",
        "--batch-check=%(objecttype)",
        body="".join(oid + "\n" for oid in tips.values()).encode(),
        limit=LISTING,
    )
    checked = set()
    for (name, oid), kind in zip(tips.items(), values.splitlines(), strict=True):
        if kind == b"commit":
            continue
        if kind != b"tag" or not name.startswith(refs.TAGS):
            raise Stop("remote_error")
        if oid not in checked:
            tag = run(path, "cat-file", "tag", oid)
            match = re.match(rb"object ([a-f0-9]{40})\ntype commit\n", tag)
            if not match or run(path, "cat-file", "-t", match[1].decode()) != b"commit\n":
                raise Stop("remote_error")
            checked.add(oid)


def stage(path, tips, pack):
    if tips:
        storage.unpack(path, pack)
        types(path, tips)
        run(
            path,
            "fsck",
            "--strict",
            "--no-reflogs",
            "--no-dangling",
            *set(tips.values()),
            limit=LISTING,
            timeout=60,
        )


def snapshot_pack(path, tips):
    return storage.pack(path, sorted(set(tips.values()))) if tips else b""


def ancestor(path, old, new):
    try:
        return run(path, "merge-base", "--is-ancestor", old, new, missing_ok=True) is not None
    except GitFailure:
        # A complete selected closure need not contain a divergent destination.
        if (
            run(path, "cat-file", "--batch-check=%(objecttype)", body=(old + "\n").encode())
            == f"{old} missing\n".encode()
        ):
            return False
        raise


def publish(repo, changes, pack):
    path = repository_path(repo)
    if pack:
        storage.unpack(path, pack)
    commands = ["start"]
    for change in changes:
        name = change["ref"]
        if change["after"]:
            commands.extend(["update " + name, change["after"], change["before"] or refs.ZERO])
        else:
            commands.extend(["delete " + name, change["before"]])
    commands.extend(["prepare", "commit", ""])
    run(
        path,
        "-c",
        "core.fsync=committed",
        "update-ref",
        "--no-deref",
        "--stdin",
        "-z",
        body="\0".join(commands).encode(),
    )
