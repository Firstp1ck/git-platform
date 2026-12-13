import fcntl
import os
import stat
from contextlib import contextmanager

from django.conf import settings
from django.core.management.base import CommandError


@contextmanager
def exclusive(repo_id, kind="delivery"):
    path = settings.DATA / f".{kind}-{repo_id}.lock"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb"):
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
            or info.st_nlink != 1
        ):
            raise CommandError(f"Unsafe {kind} lock.")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CommandError(f"Repository {repo_id} {kind} is busy. Try again.") from None
        yield fd
