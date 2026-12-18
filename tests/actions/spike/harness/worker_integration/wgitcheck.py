"""F9 checkout cleanliness from the supervisor's side, without running Git.

expected/checkout-composite-r3.json asks for independent Git plumbing on a
workspace snapshot the workload cannot change while it is read. The
repository was written by the workload, so running git on it could execute
its configuration (hooks, fsmonitor, filters). This module instead reads
the files Git itself would read and recomputes the answers:

* HEAD: .git/HEAD, a loose ref or packed-refs;
* tree: the loose commit object's first line (zlib, bounded); a packed
  commit is reported as None, which never matches;
* clean status: every index (v2/v3) entry's blob SHA-1 equals the SHA-1 of
  the work-tree file and the work tree holds no file the index does not;
* staged changes: the index's paths, modes and blob IDs equal the frozen
  commit's files (compatibility/manifest.json), passed in by the supervisor
  from its plan, so a change staged with git add cannot look clean;
* credentials: the local config has no http.<url>.extraheader and no
  credential section or key;
* token: the synthetic token's bytes occur in no workspace file and not in
  the local config.

Only booleans, counts and the two object IDs leave this module; the token
never does. Every read is bounded and no link is followed.
"""

import hashlib
import os
import re
import stat
import struct
import zlib

FILE_MAX = 16 * 1024 * 1024
FILES_MAX = 4096
CONFIG_MAX = 1024 * 1024
OBJECT_MAX = 1024 * 1024
OID = re.compile(r"[0-9a-f]{40}")


def _read(path, limit):
    """Bytes of a regular file opened without following a final link, or None (missing, special, oversize)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            return None
        data = handle.read(limit + 1)
    return data if len(data) <= limit else None


def head_commit(git):
    head = _read(os.path.join(git, "HEAD"), 4096)
    if head is None:
        return None
    text = head.decode(errors="replace").strip()
    if OID.fullmatch(text):
        return text
    if not text.startswith("ref: refs/"):
        return None
    ref = text[5:]
    if ".." in ref.split("/"):
        return None
    loose = _read(os.path.join(git, ref), 4096)
    if loose is not None:
        value = loose.decode(errors="replace").strip()
        return value if OID.fullmatch(value) else None
    packed = _read(os.path.join(git, "packed-refs"), CONFIG_MAX) or b""
    for line in packed.decode(errors="replace").splitlines():
        parts = line.split(" ")
        if len(parts) == 2 and parts[1] == ref and OID.fullmatch(parts[0]):
            return parts[0]
    return None


def commit_tree(git, oid):
    """The tree ID of a loose commit object, or None (packed, missing, malformed)."""
    if oid is None:
        return None
    raw = _read(os.path.join(git, "objects", oid[:2], oid[2:]), OBJECT_MAX)
    if raw is None:
        return None
    try:
        data = zlib.decompressobj().decompress(raw, OBJECT_MAX)
    except zlib.error:
        return None
    if hashlib.sha1(data).hexdigest() != oid or not data.startswith(b"commit "):
        return None
    body = data.split(b"\0", 1)[1] if b"\0" in data else b""
    first = body.split(b"\n", 1)[0].decode(errors="replace")
    return first[5:] if first.startswith("tree ") and OID.fullmatch(first[5:]) else None


def index_entries(git, modes=None):
    """{path: blob oid} from a version 2 or 3 index, or None when it cannot be read in full.

    modes: a dict that receives {path: octal mode string} for the same entries.
    """
    data = _read(os.path.join(git, "index"), FILE_MAX)
    if data is None or len(data) < 32 or data[:4] != b"DIRC":
        return None
    if hashlib.sha1(data[:-20]).digest() != data[-20:]:
        return None
    version, count = struct.unpack(">II", data[4:12])
    if version not in (2, 3):
        return None
    entries, offset = {}, 12
    for _ in range(count):
        if offset + 62 > len(data) - 20:
            return None
        oid = data[offset + 40:offset + 60].hex()
        mode = struct.unpack(">I", data[offset + 24:offset + 28])[0]
        flags = struct.unpack(">H", data[offset + 60:offset + 62])[0]
        start = offset + 62 + (2 if version == 3 and flags & 0x4000 else 0)
        end = data.find(b"\0", start)
        if end < 0:
            return None
        path = data[start:end].decode(errors="replace")
        entries[path] = oid
        if modes is not None:
            modes[path] = f"{mode:o}"
        offset += ((end - offset) // 8 + 1) * 8
    return entries


def worktree_files(root):
    """{relative path: absolute path} of non-directory entries outside .git, and whether the walk was complete."""
    files, complete = {}, True
    for top, dirs, names in os.walk(root, followlinks=False):
        if top == root:
            dirs[:] = [d for d in dirs if d != ".git"]
        for name in names:
            if len(files) >= FILES_MAX:
                return files, False
            path = os.path.join(top, name)
            files[os.path.relpath(path, root)] = path
    return files, complete


def blob_oid(path):
    data = _read(path, FILE_MAX)
    if data is None:
        return None
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def config_flags(text):
    """(extraheader present, credential entry present) in a Git config, by section and key name."""
    extraheader = credential = False
    section = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped[1:stripped.find("]")].split(None, 1)[0].lower() if "]" in stripped else ""
            if section == "credential":
                credential = True
            continue
        key = stripped.split("=", 1)[0].strip().lower()
        if section == "http" and key == "extraheader":
            extraheader = True
        if key in ("credential", "helper") and section in ("credential", "http"):
            credential = True
    return extraheader, credential


def token_present(token, files, config):
    needle = token.encode()
    if needle in config:
        return True
    for path in files.values():
        data = _read(path, FILE_MAX)
        if data is None or needle in data:
            return True  # an unreadable file is not proof of absence
    return False


def check(repo, token, expect_head=None, expect_tree=None, expect_index=None):
    """F9 facts for the repository at repo (a workspace checkout). Never raises on workload content.

    expect_index: {path: {"mode", "git_blob"}} of the frozen commit; index_matches is True only when the
    index holds exactly those entries. Without it index_matches is None.
    """
    git = os.path.join(repo, ".git")
    config = _read(os.path.join(git, "config"), CONFIG_MAX)
    files, complete = worktree_files(repo) if os.path.isdir(repo) else ({}, False)
    facts = {"repo_present": os.path.isdir(git), "config_read": config is not None, "worktree_complete": complete,
             "worktree_files": len(files)}
    extraheader, credential = config_flags((config or b"").decode(errors="replace"))
    facts.update(extraheader=extraheader, credential=credential,
                 token_absent=bool(token) and config is not None and complete and
                 not token_present(token, files, config or b""))
    head = head_commit(git)
    tree = commit_tree(git, head)
    facts.update(head=head, tree=tree, head_matches=expect_head is not None and head == expect_head,
                 tree_matches=expect_tree is not None and tree == expect_tree)
    modes = {}
    entries = index_entries(git, modes)
    facts["index_matches"] = None if expect_index is None else entries is not None and {
        p: (modes[p], oid) for p, oid in entries.items()} == {
        p: (e.get("mode"), e.get("git_blob")) for p, e in expect_index.items()}
    if entries is None or not complete:
        facts.update(index_read=entries is not None, status_clean=False, untracked=None)
        return facts
    untracked = sorted(set(files) - set(entries))
    modified = [p for p, oid in entries.items() if p not in files or blob_oid(files[p]) != oid]
    facts.update(index_read=True, untracked=len(untracked), modified=len(modified),
                 status_clean=not untracked and not modified)
    return facts
