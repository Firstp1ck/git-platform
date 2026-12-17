"""Read operator-provisioned LFS bytes under the caller's source publication lock."""

import hashlib
import os
import re
import stat
from contextlib import ExitStack, contextmanager

from django.conf import settings

from .. import export
from ..errors import Unavailable, missing
from ..git import repository_path
from ..spaces.storage import run
from .source_snapshot import REF, _check_time, _contents

MAX_OBJECT = 32 * 1024**2
_POINTER = re.compile(
    rb"version https://git-lfs\.github\.com/spec/v1\n"
    rb"oid sha256:([0-9a-f]{64})\nsize (0|[1-9][0-9]*)\n"
)


def pointers(path, *, deadline) -> dict[str, int]:
    """Return canonical LFS identities from a live source_snapshot.snapshot."""
    _check_time(deadline)

    def read(*args, **kwargs):
        return run(path, *args, deadline=deadline, **kwargs)

    # Paths are opaque bytes and play no part in pointer authorization.
    entries = read(
        "ls-tree",
        "-r",
        "--format=%(objectmode) %(objectname) %(objectsize)",
        REF,
        "--",
        limit=export.MAX_FILES * 64,
    )
    candidates = {}
    for entry in entries.splitlines():
        mode, blob, size = entry.split()
        if mode in (b"100644", b"100755") and int(size) < 1024:
            candidates[blob] = int(size)

    allowed = {}
    for data in _contents(read, candidates, b"blob", candidates.values(), deadline):
        if match := _POINTER.fullmatch(data):
            oid, size = match[1].decode("ascii"), int(match[2])
            if size <= MAX_OBJECT and allowed.setdefault(oid, size) != size:
                raise Unavailable("Source LFS pointers")
    _check_time(deadline)
    return allowed


@contextmanager
def _pin(repo, oid):
    root = repository_path(repo)
    if root.parent != settings.DATA / "repos" or not re.fullmatch(r"[0-9]+\.git", root.name):
        raise missing()
    with ExitStack() as stack:
        directory = None
        for part in (settings.DATA, "repos", root.name, "lfs", "objects", oid[:2], oid[2:4]):
            directory = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            stack.callback(os.close, directory)
        # O_PATH pins even a device or FIFO without opening it for I/O.
        fd = os.open(oid, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
        stack.callback(os.close, fd)
        yield fd


def read_object(repo, allowed, oid, *, deadline) -> bytes:
    """Verify a single allowed object in this repository before releasing any bytes."""
    _check_time(deadline)
    if not isinstance(oid, str) or not re.fullmatch("[0-9a-f]{64}", oid):
        raise missing()
    size = allowed.get(oid)
    if type(size) is not int or not 0 <= size <= MAX_OBJECT:
        raise missing()
    try:
        with _pin(repo, oid) as fd:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size != size:
                raise missing()
            _check_time(deadline)
            with open(f"/proc/self/fd/{fd}", "rb") as stream:
                data = stream.read(size + 1)
            _check_time(deadline)
            if len(data) != size or hashlib.sha256(data).hexdigest() != oid:
                raise missing()
            # Rewalk from the trusted root to detect replacement of any ancestor.
            with _pin(repo, oid) as current:
                after = os.fstat(current)
                if (
                    not os.path.samestat(before, after)
                    or after.st_ctime_ns != before.st_ctime_ns
                    or after.st_nlink != 1
                    or after.st_size != size
                ):
                    raise missing()
    except OSError:
        raise missing() from None
    _check_time(deadline)
    return data
