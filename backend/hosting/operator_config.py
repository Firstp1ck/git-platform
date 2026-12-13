"""Read a bounded, service-owned JSON file outside the data and web roots."""

import json
import os
import stat
from pathlib import Path

from django.conf import settings

from .api import unique_fields

MAX_BYTES = 64 * 1024


def read_operator_file(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError
    if any(path.is_relative_to(root.resolve()) for root in (settings.DATA, settings.WEB_ROOT)):
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > MAX_BYTES
            or Path(f"/proc/self/fd/{fd}").resolve(strict=True) != path
        ):
            raise ValueError
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise ValueError
    return json.loads(raw.decode(), object_pairs_hook=unique_fields)
