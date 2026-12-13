"""Resolve only exact user refs. Only verified raw object IDs enter revision syntax."""

import re

from .browse import decode
from .errors import LIST_LIMIT, Limit, Problem, Unavailable, invalid
from .publication import OID


def resolve(work, kind, name):
    max_bytes = 4096 if kind == "branch" else 1024
    if kind not in ("branch", "tag") or not name or len(name.encode()) > max_bytes:
        raise invalid()
    ref = ("refs/heads/" if kind == "branch" else "refs/tags/") + name
    if work.run("check-ref-format", ref, missing_ok=True) is None:
        raise invalid("Expected an exact Git reference name.")
    return work.ref(ref)


def exact(work, kind, name, expected=None):
    if expected is not None and not re.fullmatch(OID, expected):
        raise invalid()
    oid = resolve(work, kind, name)
    if not oid:
        raise Problem(404, "ref_not_found", "The Git reference is missing.")
    if expected is not None and oid != expected:
        raise Problem(409, "revision_changed", "The selected source changed.")
    return oid


def object_info(line):
    match = re.fullmatch(rb"([0-9a-f]{40}) (tag|commit|blob|tree)", line)
    if not match:
        raise Unavailable("Git object lookup")
    return match[1].decode("ascii"), match[2].decode("ascii")


def describe(work, refs):
    if not refs:
        return []
    # The * atoms in for-each-ref peel one level only. Ask Git for both
    # raw and fully peeled objects in a single bounded process.
    batch = "".join(f"{oid}\n{oid}^{{}}\n" for _, oid in refs)
    lines = work.run(
        "cat-file", "--batch-check=%(objectname) %(objecttype)", body=batch.encode()
    ).splitlines()
    if len(lines) != 2 * len(refs):
        raise Unavailable("Git tag inspection")
    result = []
    for index, (name, oid) in enumerate(refs):
        raw, kind = object_info(lines[2 * index])
        target, target_kind = object_info(lines[2 * index + 1])
        if raw != oid or target_kind == "tag":
            raise Unavailable("Git tag inspection")
        result.append(
            {
                "name": name,
                "oid": oid,
                "kind": kind,
                "target_kind": target_kind,
                "commit": target if target_kind == "commit" else None,
            }
        )
    return result


def tags(work, name=None):
    if name is not None:
        return describe(work, [(name, exact(work, "tag", name))])
    listing = work.run(
        "for-each-ref",
        "--sort=refname",
        f"--count={LIST_LIMIT + 1}",
        "--format=%(refname:strip=2)%00%(objectname)",
        "refs/tags/",
    ).splitlines()
    if len(listing) > LIST_LIMIT:
        raise Limit()
    refs = []
    for line in listing:
        name, _, raw = line.partition(b"\0")
        if len(name) > 1024:
            raise invalid("This repository contains an unsupported tag name.")
        if not re.fullmatch(rb"[0-9a-f]{40}", raw):
            raise Unavailable("Git tag listing")
        refs.append((decode(name), raw.decode("ascii")))
    return describe(work, refs)


def pinned_commit(work, kind, name, oid):
    # Publication metadata has a smaller budget than review branch names.
    if len(name.encode()) > 1024:
        raise invalid()
    exact(work, kind, name, oid)
    info = describe(work, [(name, oid)])[0]
    if not info["commit"]:
        raise Problem(409, "source_unavailable", "Choose a tag that points to a commit.")
    return info["commit"]


def source_state(work, source):
    current = resolve(work, source["kind"], source["name"])
    if not current:
        return "missing"
    return "current" if current == source["oid"] else "moved"
