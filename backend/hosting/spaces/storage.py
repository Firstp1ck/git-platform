"""Only application-selected paths may identify a Git destination."""

import os
import secrets
import tempfile
import time
from contextlib import contextmanager

from django.conf import settings

from ..errors import Unavailable
from ..git import HTTP_TIMEOUT, budget, git


def opaque():
    return secrets.token_hex(16)


def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
def stage(*fds, branch="main"):
    staging = settings.DATA / "staging"
    if staging.is_symlink():
        raise Unavailable("Staging")
    staging.mkdir(mode=0o700, exist_ok=True)
    with (
        budget(time.monotonic() + HTTP_TIMEOUT, fds),
        tempfile.TemporaryDirectory(dir=staging) as tmp,
    ):
        from pathlib import Path

        path = Path(tmp) / "store.git"
        empty(path, branch)
        yield path
