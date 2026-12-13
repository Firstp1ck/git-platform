"""Export raw blobs only. No checkout, filters, archive attributes or working Git directory."""

import hashlib
import re
import time

from .errors import Limit, Unavailable
from .git import GitTimeout, git

MAX_FILES = 4096
MAX_FILE = 8 * 1024**2
MAX_TOTAL = 32 * 1024**2


def manifest(data):
    seen = set()
    files = []
    total = 0
    for line in data.removesuffix(b"\0").split(b"\0") if data else ():
        header, raw = line.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        name = raw.decode()
        if (
            not re.fullmatch(rb"[0-9a-f]{40}", oid)
            or name in seen
            or "\\" in name
            or any(part.casefold() in ("", ".", "..", ".git") for part in name.split("/"))
            or any(c < 32 or c == 127 for c in raw)
        ):
            raise Unavailable("Unsafe Git tree")
        seen.add(name)
        if (mode, kind) == (b"040000", b"tree"):
            continue
        if mode not in (b"100644", b"100755") or kind != b"blob" or not size.isdigit():
            raise Unavailable("Unsupported Git entry")
        length = int(size)
        total += length
        if len(files) >= MAX_FILES or length > MAX_FILE or total > MAX_TOTAL:
            raise Limit()
        files.append((name, mode, oid, length))
    return files


def export(run, path, until):
    deadline = min(until, time.monotonic() + 10)
    options = dict(repo=run.repo, deadline=deadline)
    files = manifest(
        git("ls-tree", "-rtzl", "--full-tree", run.oid, "--", limit=20 * 1024**2, **options)
    )
    body = b"".join(oid + b"\n" for _, _, oid, _ in files)
    data = git("cat-file", "--batch", body=body, limit=MAX_TOTAL + MAX_FILES * 64, **options)
    offset = 0
    for name, mode, oid, size in files:
        if time.monotonic() >= deadline:
            raise GitTimeout()
        header = oid + b" blob " + str(size).encode() + b"\n"
        if not data.startswith(header, offset):
            raise Unavailable("Git export")
        start = offset + len(header)
        content = data[start : start + size]
        offset = start + size + 1
        if (
            data[offset - 1 : offset] != b"\n"
            or hashlib.sha1(f"blob {size}\0".encode() + content).hexdigest().encode() != oid
        ):
            raise Unavailable("Git export")
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with target.open("xb") as stream:
            stream.write(content)
        target.chmod(0o700 if mode == b"100755" else 0o600)
    if len(data) != offset:
        raise Unavailable("Git export")
